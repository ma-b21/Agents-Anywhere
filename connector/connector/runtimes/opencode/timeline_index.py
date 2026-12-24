"""Source-bound, bounded ordering index. No message bodies or payload replay."""

from __future__ import annotations

import hashlib
import os
import re
import secrets
import sqlite3
import uuid
from contextlib import closing
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from connector.core.json_kv import JsonKeyValueStore
from connector.runtime_protocol.errors import RuntimeUnavailableError
from connector.runtimes.opencode.identity import (
    MAX_SAFE_INTEGER,
    SourceIdentityStore,
    VerifiedSource,
)
from connector.runtimes.opencode.timeline import MAX_MESSAGE_PARTS

INDEX_BINDING_KEY = "opencode.timelineIndexBinding"
MESSAGE_SLOT_WIDTH = MAX_MESSAGE_PARTS + 2
MAX_ORDER_SEQ = 2_147_483_647  # Server's PostgreSQL INTEGER column.
# Leave space for a complete 100k-message history before the first page
# shown on open. Existing zero-based timelines retain their original slots.
_INITIAL_TAIL_SLOT = 100000
# One bounded suffix reservation, including the user before a long tool run.
# Stay below SQLite's default parameter limit even on older installations.
MAX_RECENT_SLOTS = 240
_HEX = re.compile(r"[0-9a-f]{64}\Z")
_TOKEN = re.compile(r"[0-9a-f]{32}\Z")
_SESSION = re.compile(r"opencode-[0-9a-f]{64}\Z")
_SCHEMA_V1 = {
    "header": "CREATE TABLE header(id INTEGER PRIMARY KEY CHECK(id=1), version INTEGER, "
    "generation TEXT, incarnation TEXT, revision INTEGER, scan TEXT, scan_session TEXT)",
    "sessions": "CREATE TABLE sessions(id TEXT PRIMARY KEY)",
    "messages": "CREATE TABLE messages(session TEXT, native TEXT, slot INTEGER, "
    "PRIMARY KEY(session,native), UNIQUE(session,slot))",
    "staging": "CREATE TABLE staging(position INTEGER PRIMARY KEY, native TEXT UNIQUE)",
}
_SCHEMA_V2 = {
    **_SCHEMA_V1,
    "parts": "CREATE TABLE parts(session TEXT, native TEXT, item TEXT PRIMARY KEY, "
    "slot INTEGER, digest TEXT, revision INTEGER, hidden INTEGER, "
    "UNIQUE(session,native,slot), FOREIGN KEY(session,native) REFERENCES messages(session,native))",
}
_SCHEMA_V3 = {
    **_SCHEMA_V2,
    "receipts": "CREATE TABLE receipts(item TEXT PRIMARY KEY, attempt TEXT, batch TEXT, "
    "pending_revision INTEGER, pending_digest TEXT, accepted_revision INTEGER, accepted_digest TEXT, "
    "FOREIGN KEY(item) REFERENCES parts(item))",
}
_SCHEMA = {
    **_SCHEMA_V3,
    "layouts": "CREATE TABLE layouts(session TEXT PRIMARY KEY, revision INTEGER UNIQUE, "
    "observed INTEGER, FOREIGN KEY(session) REFERENCES sessions(id))",
    "presence": "CREATE TABLE presence(session TEXT, native TEXT, layout_revision INTEGER, "
    "present INTEGER, PRIMARY KEY(session,native), "
    "FOREIGN KEY(session,native) REFERENCES messages(session,native), "
    "FOREIGN KEY(session) REFERENCES layouts(session))",
}


def _validate_receipt_row(row, head):
    """Joined part facts constrain both pending and Server-receipt-accepted facts."""
    if (
        not isinstance(row["item"], str)
        or not _HEX.fullmatch(row["item"])
        or type(row["part_revision"]) is not int
        or not 1 <= row["part_revision"] <= head["revision"]
        or not isinstance(row["part_digest"], str)
        or not _HEX.fullmatch(row["part_digest"])
    ):
        raise OpenCodeIndexError()
    pending = tuple(
        row[key] for key in ("attempt", "batch", "pending_revision", "pending_digest")
    )
    accepted = tuple(row[key] for key in ("accepted_revision", "accepted_digest"))
    if all(value is None for value in pending + accepted):
        raise OpenCodeIndexError()
    if any(value is not None for value in pending):
        if (
            not isinstance(row["attempt"], str)
            or not _TOKEN.fullmatch(row["attempt"])
            or not isinstance(row["batch"], str)
            or not _HEX.fullmatch(row["batch"])
        ):
            raise OpenCodeIndexError()
        pairs = (pending[2:],)
    else:
        pairs = ()
    if any(value is not None for value in accepted):
        pairs += (accepted,)
    for revision, digest in pairs:
        if (
            type(revision) is not int
            or not 1 <= revision <= row["part_revision"]
            or not isinstance(digest, str)
            or not _HEX.fullmatch(digest)
            or (revision == row["part_revision"] and digest != row["part_digest"])
        ):
            raise OpenCodeIndexError()


class OpenCodeIndexError(RuntimeUnavailableError):
    code = "opencode_timeline_index_unavailable"

    def __init__(self, reason="storage"):
        super().__init__(
            {
                "storage": "OpenCode timeline index is unavailable; repair and restart",
                "capacity": "OpenCode timeline index reached its bounded capacity",
                "busy": "OpenCode timeline index is busy; reconcile after backoff",
                "layout": "OpenCode history layout is incomplete or changed; native reconciliation is required",
            }[reason]
        )
        self.reason = reason


@dataclass(frozen=True, slots=True)
class IndexLimits:
    max_sessions: int = 1024
    max_messages: int = 100000
    max_staged: int = 100000
    max_parts: int = 250000
    # Leave 1 MiB for rollback-journal framing within its separate 64 MiB cap.
    max_main_bytes: int = 63 * 1024 * 1024

    def __post_init__(self):
        for value, ceiling in (
            (self.max_sessions, 1024),
            (self.max_messages, 100000),
            (self.max_staged, 100000),
            (self.max_parts, 250000),
            (self.max_main_bytes, 63 * 1024 * 1024),
        ):
            if type(value) is not int or not 1 <= value <= ceiling:
                raise ValueError("Invalid OpenCode timeline index budget")
        if self.max_main_bytes < 32768 or self.max_main_bytes % 4096:
            raise ValueError("Invalid OpenCode timeline index page budget")


@dataclass(frozen=True, slots=True)
class LayoutScan:
    generation: str
    session_id: str
    token: str


@dataclass(frozen=True, slots=True)
class LayoutCommit:
    session_id: str
    observed_messages: int
    revision: int
    generation: str
    incarnation: str


@dataclass(frozen=True, slots=True)
class MissingMessage:
    native_hash: str
    first_order_seq: int


@dataclass(frozen=True, slots=True)
class MissingMessagePage:
    items: tuple[MissingMessage, ...]
    next_cursor: str | None


def _uuid(value):
    if not isinstance(value, str):
        return False
    try:
        parsed = uuid.UUID(value)
        return parsed.version == 4 and str(parsed) == value
    except ValueError:
        return False


def _native_id(value, prefix):
    if (
        not isinstance(value, str)
        or not value.startswith(prefix)
        or len(value) > 512
        or len(value) <= len(prefix)
        or any(ord(char) < 33 or ord(char) == 127 for char in value)
    ):
        raise OpenCodeIndexError("layout")
    invalid = False
    try:
        value.encode("utf-8")
    except UnicodeError:
        invalid = True
    if invalid:
        raise OpenCodeIndexError("layout")
    return value


def _native_hash(value):
    value = _native_id(value, "msg_")
    return hashlib.sha256(value.encode()).hexdigest()


class TimelineIndex:
    """One synchronous owner on the runtime loop; transactions are short/bounded.

    Construction does no I/O. initialize() is explicit and requires a verified
    source. The caller owns stream/window fences around every async operation.
    PartLedger and TimelineReceiptJournal share this index's single owner.
    The index itself neither publishes nor makes history complete.
    """

    def __init__(
        self,
        kv: JsonKeyValueStore,
        identity: SourceIdentityStore,
        path: Path,
        *,
        limits=None,
    ):
        self._kv = kv
        self._identity = identity
        self.path = Path(path).resolve(strict=False)
        self.limits = limits or IndexLimits()
        self._binding: dict[str, Any] | None = None
        self._failed = False
        self._layouts: dict[str, LayoutCommit] = {}

    def _fail(self):
        self._failed = True
        self._layouts.clear()
        self._identity.fence()
        raise OpenCodeIndexError()

    def _check(self, source):
        if self._failed:
            raise OpenCodeIndexError()
        self._identity.assert_current(source)

    def _read_binding(self):
        missing = object()
        failed = False
        try:
            value = (
                self._kv.read_document()["values"].get(INDEX_BINDING_KEY, missing)
                if isinstance(self._kv, JsonKeyValueStore)
                else self._kv.get(INDEX_BINDING_KEY)
            )
            if not isinstance(self._kv, JsonKeyValueStore) and value is None:
                value = missing
        except Exception:  # noqa: BLE001
            failed = True
        if failed:
            self._fail()
        if value is missing:
            return None
        if (
            not isinstance(value, dict)
            or value.keys() != {"version", "generation", "incarnation", "revisionFloor"}
            or type(value["version"]) is not int
            or value["version"] != 1
            or not _uuid(value["generation"])
            or not _uuid(value["incarnation"])
            or type(value["revisionFloor"]) is not int
            or not 0 <= value["revisionFloor"] <= MAX_SAFE_INTEGER
        ):
            self._fail()
        return dict(value)

    def _persist_binding(self, source, binding, *, expected):
        self._check(source)
        if self._read_binding() != expected:
            self._fail()
        failed = False
        try:
            self._kv.set(INDEX_BINDING_KEY, binding)
        except Exception:  # noqa: BLE001
            failed = True
        if failed:
            self._fail()
        self._check(source)
        self._binding = dict(binding)

    def _connect(self):
        if self.path.stat().st_size > self.limits.max_main_bytes:
            raise OpenCodeIndexError("capacity")
        journal = Path(str(self.path) + "-journal")
        if journal.exists() and journal.stat().st_size > 64 * 1024 * 1024:
            raise OpenCodeIndexError("capacity")
        conn = sqlite3.connect(self.path.as_uri() + "?mode=rw", uri=True, timeout=0.25)
        try:
            conn.row_factory = sqlite3.Row
            conn.execute("PRAGMA trusted_schema=OFF")
            conn.execute("PRAGMA foreign_keys=ON")
            conn.execute("PRAGMA synchronous=FULL")
            if conn.execute("PRAGMA journal_mode").fetchone()[0] != "delete":
                raise OpenCodeIndexError()
            if conn.execute("PRAGMA page_size").fetchone()[0] != 4096:
                raise OpenCodeIndexError()
            conn.execute(f"PRAGMA max_page_count={self.limits.max_main_bytes // 4096}")
            return conn
        except BaseException:
            conn.close()
            raise

    @staticmethod
    def _header(conn):
        row = conn.execute("SELECT * FROM header WHERE id=1").fetchone()
        if (
            row is None
            or type(row["version"]) is not int
            or row["version"] not in (1, 2, 3, 4)
            or not _uuid(row["generation"])
            or not _uuid(row["incarnation"])
            or type(row["revision"]) is not int
            or not 0 <= row["revision"] <= MAX_SAFE_INTEGER
            or (row["scan"] is None) != (row["scan_session"] is None)
            or (
                row["scan"] is not None
                and (
                    not isinstance(row["scan"], str)
                    or not _TOKEN.fullmatch(row["scan"])
                    or not isinstance(row["scan_session"], str)
                    or not _SESSION.fullmatch(row["scan_session"])
                )
            )
        ):
            raise OpenCodeIndexError()
        return row

    def _execute(self, source, action, *, binding=None):
        self._check(source)
        if (
            binding is None
            and self._binding is not None
            and self._binding["generation"] != source.generation
        ):
            raise OpenCodeIndexError()
        binding = binding or self._binding
        if binding is None:
            raise OpenCodeIndexError()
        if self._read_binding() != binding:
            self._fail()
        failure = None
        result = None
        try:
            with closing(self._connect()) as conn, conn:
                conn.execute("BEGIN IMMEDIATE")
                head = self._header(conn)
                if (
                    head["generation"] != binding["generation"]
                    or head["incarnation"] != binding["incarnation"]
                    or head["revision"] < binding["revisionFloor"]
                ):
                    raise OpenCodeIndexError()
                result = action(conn, head)
        except OpenCodeIndexError as exc:
            failure = exc.reason
        except sqlite3.Error as exc:
            code = getattr(exc, "sqlite_errorcode", 0) & 255
            failure = (
                "busy"
                if code in (sqlite3.SQLITE_BUSY, sqlite3.SQLITE_LOCKED)
                else ("capacity" if code == sqlite3.SQLITE_FULL else "storage")
            )
        except (OSError, ValueError, TypeError, KeyError, IndexError):
            failure = "storage"
        if failure == "storage":
            self._fail()
        if failure is not None:
            raise OpenCodeIndexError(failure)
        self._check(source)
        return result

    def initialize(self, source: VerifiedSource):
        self._layouts.clear()
        self._check(source)
        binding = self._read_binding()
        failed = False
        try:
            exists = self.path.exists()
        except OSError:
            failed = True
        if failed or (binding is None) != (not exists):
            self._fail()
        if binding is None:
            binding = {
                "version": 1,
                "generation": source.generation,
                "incarnation": str(uuid.uuid4()),
                "revisionFloor": 0,
            }
            try:
                fd = os.open(self.path, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600)
                os.close(fd)
                with closing(self._connect()) as conn, conn:
                    for statement in _SCHEMA.values():
                        conn.execute(statement)
                    conn.execute("PRAGMA user_version=4")
                    conn.execute(
                        "INSERT INTO header VALUES(1,4,?,?,0,NULL,NULL)",
                        (source.generation, binding["incarnation"]),
                    )
            except (OSError, sqlite3.Error, OpenCodeIndexError):
                failed = True
            if failed:
                self._fail()  # Preserve a half-initialized file; never reset it.
            self._persist_binding(source, binding, expected=None)

        def validate(conn, head):
            schema = {1: _SCHEMA_V1, 2: _SCHEMA_V2, 3: _SCHEMA_V3, 4: _SCHEMA}[
                head["version"]
            ]
            objects = conn.execute(
                "SELECT name,type,sql FROM sqlite_master WHERE name NOT GLOB 'sqlite_*'"
            ).fetchall()
            if (
                len(objects) != len(schema)
                or {row["name"] for row in objects} != set(schema)
                or any(
                    row["type"] != "table" or row["sql"] != schema[row["name"]]
                    for row in objects
                )
            ):
                raise OpenCodeIndexError()
            if (
                conn.execute("PRAGMA user_version").fetchone()[0] != head["version"]
                or conn.execute("PRAGMA quick_check(1)").fetchone()[0] != "ok"
            ):
                raise OpenCodeIndexError()
            for table, ceiling in (
                ("sessions", 1024),
                ("messages", 100000),
                ("staging", 100000),
            ):
                if (
                    conn.execute(f"SELECT COUNT(*) FROM {table}").fetchone()[0]
                    > ceiling
                ):
                    raise OpenCodeIndexError()
            if head["version"] >= 2:
                if conn.execute("PRAGMA foreign_key_check").fetchone() is not None:
                    raise OpenCodeIndexError()
                if conn.execute("SELECT COUNT(*) FROM parts").fetchone()[0] > 250000:
                    raise OpenCodeIndexError()
                if conn.execute(
                    "SELECT 1 FROM parts GROUP BY session,native HAVING MIN(slot)<>0 LIMIT 1"
                ).fetchone():
                    raise OpenCodeIndexError()
                for row in conn.execute(
                    "SELECT p.*,m.slot AS message_slot FROM parts p LEFT JOIN messages m "
                    "ON m.session=p.session AND m.native=p.native"
                ):
                    if (
                        row["message_slot"] is None
                        or not isinstance(row["item"], str)
                        or not _HEX.fullmatch(row["item"])
                        or not isinstance(row["digest"], str)
                        or not _HEX.fullmatch(row["digest"])
                        or type(row["slot"]) is not int
                        or not 0 <= row["slot"] < MESSAGE_SLOT_WIDTH
                        or type(row["revision"]) is not int
                        or not 1 <= row["revision"] <= head["revision"]
                        or type(row["hidden"]) is not int
                        or row["hidden"] not in (0, 1)
                    ):
                        raise OpenCodeIndexError()
            if head["version"] in (3, 4):
                if conn.execute("SELECT COUNT(*) FROM receipts").fetchone()[0] > 250000:
                    raise OpenCodeIndexError()
                for row in conn.execute(
                    "SELECT r.*,p.revision AS part_revision,p.digest AS part_digest "
                    "FROM receipts r LEFT JOIN parts p ON p.item=r.item"
                ):
                    _validate_receipt_row(row, head)
            if head["version"] == 4:
                if (
                    conn.execute("SELECT COUNT(*) FROM layouts").fetchone()[0] > 1024
                    or conn.execute("SELECT COUNT(*) FROM presence").fetchone()[0]
                    > 100000
                    or conn.execute(
                        "SELECT 1 FROM presence p LEFT JOIN layouts l ON l.session=p.session "
                        "LEFT JOIN messages m ON m.session=p.session AND m.native=p.native "
                        "WHERE l.session IS NULL OR m.native IS NULL LIMIT 1"
                    ).fetchone()
                ):
                    raise OpenCodeIndexError()
                for row in conn.execute("SELECT session FROM layouts"):
                    self._validate_layout(conn, head, row[0])
            if conn.execute("SELECT COUNT(*) FROM header").fetchone()[0] != 1:
                raise OpenCodeIndexError()
            for row in conn.execute("SELECT id FROM sessions"):
                if not isinstance(row[0], str) or not _SESSION.fullmatch(row[0]):
                    raise OpenCodeIndexError()
            for row in conn.execute(
                "SELECT m.native,m.slot,s.id FROM messages m LEFT JOIN sessions s ON s.id=m.session"
            ):
                if (
                    row["id"] is None
                    or not isinstance(row["native"], str)
                    or not _HEX.fullmatch(row["native"])
                    or type(row["slot"]) is not int
                    or row["slot"] < 0
                    or (row["slot"] + 1) * MESSAGE_SLOT_WIDTH - 1 > MAX_ORDER_SEQ
                ):
                    raise OpenCodeIndexError()
            for position, row in enumerate(
                conn.execute("SELECT position,native FROM staging ORDER BY position")
            ):
                if (
                    head["scan"] is None
                    or row["position"] != position
                    or not isinstance(row["native"], str)
                    or not _HEX.fullmatch(row["native"])
                ):
                    raise OpenCodeIndexError()
            if head["version"] == 1:
                # The KV version describes the unchanged binding format, not
                # SQLite's schema. DDL + schema version move atomically together.
                conn.execute(_SCHEMA["parts"])
            if head["version"] < 3:
                conn.execute(_SCHEMA["receipts"])
                conn.execute("UPDATE header SET version=3 WHERE id=1")
                conn.execute("PRAGMA user_version=3")
            if head["version"] < 4:
                conn.execute(_SCHEMA["layouts"])
                conn.execute(_SCHEMA["presence"])
                conn.execute("UPDATE header SET version=4 WHERE id=1")
                conn.execute("PRAGMA user_version=4")
            if binding["generation"] != source.generation:
                # A verified NEW generation changes all AA IDs. Reset only this
                # owned index, after validating its old binding/incarnation.
                for table in (
                    "presence",
                    "layouts",
                    "receipts",
                    "parts",
                    "messages",
                    "sessions",
                    "staging",
                ):
                    conn.execute(f"DELETE FROM {table}")
                fresh = {
                    "version": 1,
                    "generation": source.generation,
                    "incarnation": str(uuid.uuid4()),
                    "revisionFloor": 0,
                }
                conn.execute(
                    "UPDATE header SET generation=?,incarnation=?,revision=0,scan=NULL,scan_session=NULL WHERE id=1",
                    (source.generation, fresh["incarnation"]),
                )
                return fresh
            return {**binding, "revisionFloor": head["revision"]}

        previous = binding
        binding = self._execute(source, validate, binding=binding)
        # Repairs only a DB-ahead-of-KV crash gap, never a DB-below-floor rollback.
        self._persist_binding(source, binding, expected=previous)

    def _session(self, source, native_id):
        _native_id(native_id, "ses")
        return self._identity.session_id(source, native_id)

    @staticmethod
    def _scan(head, source, scan):
        if (
            not isinstance(scan, LayoutScan)
            or scan.generation != source.generation
            or not isinstance(scan.token, str)
            or not _TOKEN.fullmatch(scan.token)
            or not isinstance(scan.session_id, str)
            or not _SESSION.fullmatch(scan.session_id)
            or head["scan"] is None
            or head["scan"] != scan.token
            or head["scan_session"] != scan.session_id
        ):
            raise OpenCodeIndexError("layout")

    def begin_layout(self, source, native_id):
        session_id = self._session(source, native_id)
        self._layouts.pop(session_id, None)
        scan = LayoutScan(source.generation, session_id, secrets.token_hex(16))

        def begin(conn, _head):
            conn.execute("DELETE FROM presence WHERE session=?", (session_id,))
            conn.execute("DELETE FROM layouts WHERE session=?", (session_id,))
            conn.execute("DELETE FROM staging")
            conn.execute(
                "UPDATE header SET scan=?,scan_session=? WHERE id=1",
                (scan.token, session_id),
            )

        self._execute(source, begin)
        return scan

    def append_layout_page(self, source, scan, message_ids):
        if not isinstance(message_ids, (list, tuple)) or len(message_ids) > 100:
            raise OpenCodeIndexError("layout")
        hashes = [_native_hash(value) for value in message_ids]
        if len(hashes) != len(set(hashes)):
            raise OpenCodeIndexError("layout")

        def append(conn, head):
            self._scan(head, source, scan)
            count = conn.execute("SELECT COUNT(*) FROM staging").fetchone()[0]
            if count + len(hashes) > self.limits.max_staged:
                raise OpenCodeIndexError("capacity")
            if (
                hashes
                and conn.execute(
                    f"SELECT 1 FROM staging WHERE native IN ({','.join('?' for _ in hashes)}) LIMIT 1",
                    hashes,
                ).fetchone()
            ):
                raise OpenCodeIndexError("layout")
            conn.executemany(
                "INSERT INTO staging VALUES(?,?)",
                ((count + i, value) for i, value in enumerate(hashes)),
            )

        self._execute(source, append)

    def reserve_recent(self, source, scan, message_ids):
        """Assign stable slots to a chronological suffix, never certify presence.

        Only the first import can start without an overlap. A disjoint page
        on a later open could leave a hole of unknown size, so defer it to
        the normal scan. An interrupted first import can resume after restart.
        """
        if not 1 <= len(message_ids) <= MAX_RECENT_SLOTS:
            raise OpenCodeIndexError("layout")
        hashes = [_native_hash(value) for value in message_ids]
        if len(set(hashes)) != len(hashes):
            raise OpenCodeIndexError("layout")

        def reserve(conn, head):
            self._scan(head, source, scan)
            session = scan.session_id
            tail = conn.execute(
                "SELECT MAX(slot) FROM messages WHERE session=?", (session,)
            ).fetchone()[0]
            known = dict(
                conn.execute(
                    f"SELECT native,slot FROM messages WHERE session=? AND native IN ({','.join('?' for _ in hashes)})",
                    (session, *hashes),
                )
            )
            if tail is not None:
                overlap = [known[h] for h in hashes[: len(known)] if h in known]
                if (
                    not overlap
                    or len(overlap) != len(known)
                    or overlap != sorted(overlap)
                ):
                    return False
                if len(known) != len(hashes) and overlap[-1] != tail:
                    return False
            start = _INITIAL_TAIL_SLOT if tail is None else tail + 1
            extra = hashes[len(known) :]
            if not extra:
                return True
            if (
                conn.execute("SELECT COUNT(*) FROM messages").fetchone()[0] + len(extra)
                > self.limits.max_messages
                or (start + len(extra)) * MESSAGE_SLOT_WIDTH - 1 > MAX_ORDER_SEQ
            ):
                return False
            if not conn.execute(
                "SELECT 1 FROM sessions WHERE id=?", (session,)
            ).fetchone():
                if (
                    conn.execute("SELECT COUNT(*) FROM sessions").fetchone()[0]
                    >= self.limits.max_sessions
                ):
                    return False
                conn.execute("INSERT INTO sessions VALUES(?)", (session,))
            conn.executemany(
                "INSERT INTO messages VALUES(?,?,?)",
                ((session, h, start + i) for i, h in enumerate(extra)),
            )
            return True

        return self._execute(source, reserve)

    def unpublished_recent(self, source, scan):
        """Scheduling hint only. A reserved slot can still lack its first ACK."""

        def read(conn, head):
            self._scan(head, source, scan)
            return {
                row[0]
                for row in conn.execute(
                    "SELECT m.native FROM (SELECT session,native FROM messages "
                    "WHERE session=? ORDER BY slot DESC LIMIT ?) m "
                    "WHERE NOT EXISTS (SELECT 1 FROM parts p JOIN receipts r ON r.item=p.item "
                    "WHERE p.session=m.session AND p.native=m.native AND p.slot=0 "
                    "AND r.accepted_revision=p.revision AND r.accepted_digest=p.digest "
                    "AND r.pending_revision IS NULL)",
                    (scan.session_id, MAX_RECENT_SLOTS),
                )
            }

        return self._execute(source, read)

    @staticmethod
    def _next_revision(conn, head):
        if head["revision"] >= MAX_SAFE_INTEGER:
            raise OpenCodeIndexError("capacity")
        revision = head["revision"] + 1
        conn.execute("UPDATE header SET revision=? WHERE id=1", (revision,))
        return revision

    def _floor(self, source, revision):
        self._persist_binding(
            source, {**self._binding, "revisionFloor": revision}, expected=self._binding
        )

    def finish_layout(self, source, scan, *, complete):
        if complete is not True:
            raise OpenCodeIndexError("layout")

        def finish(conn, head):
            self._scan(head, source, scan)
            first, tail = conn.execute(
                "SELECT MIN(slot),COALESCE(MAX(slot),-1) FROM messages WHERE session=?",
                (scan.session_id,),
            ).fetchone()
            # An initial suffix was already shown. Fill only the as-yet
            # unseen prefix before its reserved range. Never renumber an ACK
            # or permit an insertion between previously published messages.
            prefix = 0
            if first == _INITIAL_TAIL_SLOT:
                prefix = (
                    conn.execute(
                        "SELECT MIN(s.position) FROM staging s JOIN messages m "
                        "ON m.session=? AND m.native=s.native",
                        (scan.session_id,),
                    ).fetchone()[0]
                    or 0
                )
                if prefix:
                    conn.execute(
                        "INSERT INTO messages SELECT ?,native,?+position FROM staging WHERE position<?",
                        (scan.session_id, first - prefix, prefix),
                    )
            prior = -1
            first_new = None
            observed = 0
            for row in conn.execute(
                "SELECT s.position,m.slot FROM staging s LEFT JOIN messages m ON m.session=? AND m.native=s.native ORDER BY s.position",
                (scan.session_id,),
            ):
                observed += 1
                if row["slot"] is None:
                    first_new = row["position"] if first_new is None else first_new
                elif first_new is not None or row["slot"] <= prior:
                    raise OpenCodeIndexError("layout")
                else:
                    prior = row["slot"]
            added = 0 if first_new is None else observed - first_new
            total = conn.execute("SELECT COUNT(*) FROM messages").fetchone()[0]
            exists = conn.execute(
                "SELECT 1 FROM sessions WHERE id=?", (scan.session_id,)
            ).fetchone()
            if (
                (added or prefix)
                and (
                    total + added > self.limits.max_messages
                    or (tail + added + 1) * MESSAGE_SLOT_WIDTH - 1 > MAX_ORDER_SEQ
                )
            ) or (
                exists is None
                and conn.execute("SELECT COUNT(*) FROM sessions").fetchone()[0]
                >= self.limits.max_sessions
            ):
                raise OpenCodeIndexError("capacity")
            conn.execute("INSERT OR IGNORE INTO sessions VALUES(?)", (scan.session_id,))
            if added:
                conn.execute(
                    "INSERT INTO messages SELECT ?,native,?+position-?+1 FROM staging WHERE position>=?",
                    (scan.session_id, tail, first_new, first_new),
                )
            revision = self._next_revision(conn, head)
            conn.execute(
                "INSERT INTO layouts VALUES(?,?,?)",
                (scan.session_id, revision, observed),
            )
            conn.execute(
                "INSERT INTO presence SELECT m.session,m.native,?,"
                "CASE WHEN s.native IS NULL THEN 0 ELSE 1 END FROM messages m "
                "LEFT JOIN staging s ON s.native=m.native WHERE m.session=?",
                (revision, scan.session_id),
            )
            conn.execute("DELETE FROM staging")
            conn.execute("UPDATE header SET scan=NULL,scan_session=NULL WHERE id=1")
            return LayoutCommit(
                scan.session_id,
                observed,
                revision,
                source.generation,
                head["incarnation"],
            )

        result = self._execute(source, finish)
        self._floor(source, result.revision)
        self._layouts[result.session_id] = result
        return result

    @staticmethod
    def _validate_layout(conn, head, session_id):
        if not isinstance(session_id, str) or not _SESSION.fullmatch(session_id):
            raise OpenCodeIndexError()
        layout = conn.execute(
            "SELECT * FROM layouts WHERE session=?", (session_id,)
        ).fetchone()
        if layout is None:
            raise OpenCodeIndexError("layout")
        if (
            type(layout["revision"]) is not int
            or not 1 <= layout["revision"] <= head["revision"]
            or type(layout["observed"]) is not int
            or not 0 <= layout["observed"] <= 100000
        ):
            raise OpenCodeIndexError()
        count = present = 0
        # Stream bounded hash-only rows; never fetch all missing IDs to memory.
        for row in conn.execute(
            "SELECT m.native,m.slot,p.layout_revision,p.present FROM messages m "
            "LEFT JOIN presence p ON p.session=m.session AND p.native=m.native "
            "WHERE m.session=?",
            (session_id,),
        ):
            if (
                not isinstance(row["native"], str)
                or not _HEX.fullmatch(row["native"])
                or type(row["slot"]) is not int
                or not 0
                <= row["slot"] * MESSAGE_SLOT_WIDTH
                <= MAX_ORDER_SEQ - MESSAGE_SLOT_WIDTH + 1
                or type(row["layout_revision"]) is not int
                or row["layout_revision"] != layout["revision"]
                or type(row["present"]) is not int
                or row["present"] not in (0, 1)
            ):
                raise OpenCodeIndexError()
            count += 1
            if count > 100000:
                raise OpenCodeIndexError()
            present += row["present"]
        if (
            count > 100000
            or present != layout["observed"]
            or conn.execute(
                "SELECT COUNT(*) FROM presence WHERE session=?", (session_id,)
            ).fetchone()[0]
            != count
        ):
            raise OpenCodeIndexError()
        return layout

    def _layout_commit(self, conn, head, source, session_id, layout):
        """Check this owner's original capability and stored layout header.

        This is not a full presence audit. Page enumeration performs that audit;
        candidate users must additionally resolve their own presence/message row
        while holding the runtime's index-wide history lock.
        """
        if (
            not isinstance(layout, LayoutCommit)
            or self._layouts.get(session_id) is not layout
            or layout.session_id != session_id
            or layout.generation != source.generation
            or head["version"] != 4
            or layout.incarnation != head["incarnation"]
        ):
            raise OpenCodeIndexError("layout")
        current = conn.execute(
            "SELECT revision,observed FROM layouts WHERE session=?", (session_id,)
        ).fetchone()
        if (
            current is None
            or type(current["revision"]) is not int
            or current["revision"] != layout.revision
            or not 1 <= current["revision"] <= head["revision"]
            or type(current["observed"]) is not int
            or current["observed"] != layout.observed_messages
            or not 0 <= current["observed"] <= 100000
        ):
            raise OpenCodeIndexError("layout")

    def missing_message_page(
        self, source, native_session_id, layout, *, after=None, limit=1000
    ):
        session_id = self._session(source, native_session_id)
        if (
            not isinstance(layout, LayoutCommit)
            or self._layouts.get(session_id) is not layout
            or layout.session_id != session_id
            or layout.generation != source.generation
            or type(limit) is not int
            or not 1 <= limit <= 1000
            or (
                after is not None
                and (not isinstance(after, str) or not _HEX.fullmatch(after))
            )
        ):
            raise OpenCodeIndexError("layout")

        def read(conn, head):
            if head["version"] != 4 or layout.incarnation != head["incarnation"]:
                raise OpenCodeIndexError("layout")
            self._validate_layout(conn, head, session_id)
            self._layout_commit(conn, head, source, session_id, layout)
            if (
                after is not None
                and conn.execute(
                    "SELECT 1 FROM presence WHERE session=? AND native=? AND present=0",
                    (session_id, after),
                ).fetchone()
                is None
            ):
                raise OpenCodeIndexError("layout")
            rows = conn.execute(
                "SELECT p.native,m.slot FROM presence p JOIN messages m "
                "ON m.session=p.session AND m.native=p.native "
                "WHERE p.session=? AND p.present=0 AND p.native>? ORDER BY p.native LIMIT ?",
                (session_id, after or "", limit + 1),
            ).fetchall()
            items = tuple(
                MissingMessage(row["native"], row["slot"] * MESSAGE_SLOT_WIDTH)
                for row in rows[:limit]
            )
            return MissingMessagePage(
                items, items[-1].native_hash if len(rows) > limit else None
            )

        return self._execute(source, read)

    def undelivered_page(self, source, native_id, layout, *, after_slot=-1):
        """Current layout positions without any server ACK for the root.

        Use this only to prioritize reads. An older ACK is never authority
        to skip the ordinary content and receipt checks after reconnect.
        """
        session_id = self._session(source, native_id)
        if type(after_slot) is not int or not -1 <= after_slot <= MAX_ORDER_SEQ:
            raise OpenCodeIndexError("layout")

        def read(conn, head):
            self._layout_commit(conn, head, source, session_id, layout)
            rows = conn.execute(
                "SELECT m.native,m.slot FROM messages m JOIN presence p "
                "ON p.session=m.session AND p.native=m.native "
                "WHERE m.session=? AND m.slot>? AND p.layout_revision=? AND p.present=1 "
                "AND NOT EXISTS (SELECT 1 FROM parts a JOIN receipts r ON r.item=a.item "
                "WHERE a.session=m.session AND a.native=m.native AND a.slot=0 "
                "AND r.accepted_revision IS NOT NULL) ORDER BY m.slot LIMIT 100",
                (session_id, after_slot, layout.revision),
            ).fetchall()
            previous = after_slot
            for key, slot in rows:
                if (
                    not isinstance(key, str)
                    or not _HEX.fullmatch(key)
                    or type(slot) is not int
                    or slot <= previous
                    or (slot + 1) * MESSAGE_SLOT_WIDTH - 1 > MAX_ORDER_SEQ
                ):
                    raise OpenCodeIndexError("layout")
                previous = slot
            return [(key, slot) for key, slot in rows]

        return self._execute(source, read)

    def acknowledged_slots(self, source, native_id, layout, hashes):
        """Check at most one page against current part and receipt revisions.

        This is never sufficient by itself to skip publication. The caller must
        also own the current session read and the matching on-connection ACKs.
        """
        if not hashes:
            return {}
        if len(hashes) > 100 or any(not _HEX.fullmatch(value) for value in hashes):
            raise OpenCodeIndexError("layout")
        session_id = self._session(source, native_id)

        def read(conn, head):
            if isinstance(layout, LayoutScan):
                self._scan(head, source, layout)
                if layout.session_id != session_id:
                    raise OpenCodeIndexError("layout")
            else:
                self._layout_commit(conn, head, source, session_id, layout)
            slots = {}
            for key in hashes:
                # An outstanding intent, live preview, hide, or changed layout
                # invalidates reuse, even if the last native text was identical.
                row = conn.execute(
                    "SELECT m.slot, min(p.revision), max(p.revision), count(*), "
                    "count(CASE WHEN r.attempt IS NULL AND r.batch IS NULL "
                    "AND r.pending_revision IS NULL AND r.pending_digest IS NULL "
                    "AND r.accepted_digest=p.digest AND r.accepted_revision=p.revision THEN 1 END) "
                    "FROM messages m JOIN parts p ON p.session=m.session AND p.native=m.native "
                    "LEFT JOIN receipts r ON r.item=p.item "
                    "WHERE m.session=? AND m.native=? GROUP BY m.slot",
                    (session_id, key),
                ).fetchone()
                if row is None:
                    continue
                if (
                    type(row[0]) is not int
                    or not 0
                    <= row[0] * MESSAGE_SLOT_WIDTH
                    <= MAX_ORDER_SEQ - MESSAGE_SLOT_WIDTH + 1
                    or any(
                        type(v) is not int or not 1 <= v <= head["revision"]
                        for v in row[1:3]
                    )
                    or row[3] > MESSAGE_SLOT_WIDTH
                ):
                    raise OpenCodeIndexError()
                if row[1] == row[2] and row[3] == row[4]:
                    slots[key] = (row[0] * MESSAGE_SLOT_WIDTH, row[1], row[3])
            return slots

        return self._execute(source, read)

    def message_slot(self, source, native_id, message_id):
        session_id = self._session(source, native_id)
        native_hash = _native_hash(message_id)

        def read(conn, _head):
            row = conn.execute(
                "SELECT slot FROM messages WHERE session=? AND native=?",
                (session_id, native_hash),
            ).fetchone()
            if row is None:
                raise OpenCodeIndexError("layout")
            slot = row[0]
            if (
                type(slot) is not int
                or not 0
                <= slot * MESSAGE_SLOT_WIDTH
                <= MAX_ORDER_SEQ - MESSAGE_SLOT_WIDTH + 1
            ):
                raise OpenCodeIndexError()
            return slot * MESSAGE_SLOT_WIDTH

        return self._execute(source, read)

    def reserve_revision(self, source):
        revision = self._execute(source, self._next_revision)
        self._floor(source, revision)
        return revision
