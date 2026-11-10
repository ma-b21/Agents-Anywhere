# Reliable notice delivery v1

This is an **opt-in Connector → Server RuntimeLive transport**, initially for
OpenCode only. It does not upgrade Codex `notice.upsert`, make notices durable,
acknowledge a native model operation, or prove that a frontend saw a message.

## Wire and acknowledgement

`POST /api/v2/connector/notice-delivery` uses existing Connector Bearer
authentication and lifecycle admission. Every item must match a real session's
Connector, runtime type (`opencode`) and runtime instance. Missing sessions,
wrong bindings and unconfigured instances are rejected, not accepted no-ops.
Read-only binding validation precedes the session revision fence, which can
flush a pending timeline; it is repeated inside that fence.

Request: `{ deliveryVersion: 1, items: [...] }`, 1–64 items, at most 512 KiB of
canonical UTF-8 JSON. Each item has `deliveryId`, `operation`, `runtime`,
`runtimeId`, `sessionId`, `sourceNamespace`; `leaseId` and `notice` are present
only when required. Unknown item fields and explicit null optional envelope
fields are rejected. A notice is at most 128 KiB. Shape errors may reject the
whole HTTP request; per-item business rejections produce a complete receipt.

Operations:

- `admit`: no lease/notice. Returns the existing valid lease or allocates a
  random 64-hex lease if none is valid. This never publishes a notice.
- `reset`: requires the current lease, no notice. Atomically replaces that
  lease with a new random lease. An old reset cannot replace a newer lease.
- `upsert`: requires the current lease and notice. The notice has an explicit
  positive safe-integer `revision`, matching session/source runtime, and a
  nonempty notice ID of at most 256 code points.

Response: `{ deliveryVersion: 1, results: [...] }`. Each result contains the
original `index`, `deliveryId`, `requestDigest`, `outcome`, and optional
`leaseId`/`code`. Success outcomes carry the lease. Outcomes are `admitted`,
`published`, `duplicate`, `superseded`, `rejected`; rejected items have a code.
`requestDigest` is SHA-256 over the **entire final bound item**, JSON encoded
with Python-compatible sorted string keys, no whitespace, UTF-8, unescaped
Unicode and no non-finite numbers. Optional envelope nulls are not canonical
omissions. The Connector binds instance/source identity and removes turn IDs
before computing/verifying this boundary.

The complete response must match version, item count, ordered unique indices,
IDs, digests, valid outcomes and leases **before any checkpoint changes**.
Legacy `accepted` counts, malformed JSON, missing/duplicate results or a
different lease are unknown delivery, not success. Once the entire receipt is
valid, only matching published/duplicate items may be checkpointed; rejected
items stay dirty. `superseded` is not confirmation of the sender's current
fact: it fences delivery and requires native reconciliation.

Schemas and a shared Unicode packet are generated in
`contracts/notice-delivery/1/` by
`server/scripts/export_notice_delivery_schemas.py [--check]`. Schemas describe
shape; binding, digest, budgets, ordering and recovery are additional semantics.
This Connector-only wire is separate from frontend protocol type generation.

## Ordering and atomic boundary

One session has one live lease document, scoped to Connector/runtime instance;
the source namespace is inside it, not a second parallel publisher key. A
different namespace cannot coexist and overwrite notices in that lease. The
provider must map a genuinely different native source to a different AA
session/namespace, not rotate identity just to evade capacity limits.

For each notice the Server guard contains only revision, content digest and
settled flag, **not notice content**:

- Lower revisions are superseded.
- Equal revision + different content is `version_conflict`.
- Equal revision + equal content can be republished (`duplicate`), repairing
  an ambiguous/absent prior ACK.
- `resolved`, `closed`, `expired`, `cancelled`, `failed` are settled; they must
  have no actions, response requirement or blocking control.
- Once settled, an open/nonterminal update of that ID is superseded even at a
  higher revision. A new interaction needs a new native notice identity.

Redis workers share the session revision lock. The final transaction watches
both its owner token **and the lease document**, verifies the document again,
then writes the new guard and PUBLISHes in the same EXEC. Expiry, eviction,
reset, loss of ownership or WATCH conflict cannot resurrect an old lease.
Redis errors never fall back to local guards. Leases also include Redis
`run_id`; an AOF/RDB-restored document from another Redis process is not valid
data admission. In no-Redis single-process mode the equivalent shared locks
serialize the guard and publish; a failed publish retains its watermark and
an equal retry republishes. No success response is issued on publication
failure. No-Redis guards do not coordinate separate worker processes.

An ACK means the Server completed this ordered publication boundary, **not a
database commit or client delivery**. Pub/Sub and frontend queues remain
ephemeral. Normal OpenCode `notice.upsert` is rejected to prevent accidentally
bypassing the new guard; existing Codex/Claude notice behavior stays unchanged.

## Recovery, bounds and integration obligations

Server leases expire after one hour of inactivity. A missing/expired/old-epoch
document **never accepts upsert**: it returns `reconcile_required`. Per lease
there are at most 1,024 notice identities; adding another invalidates the
entire lease and returns `capacity_exceeded`, rather than forgetting a single
tombstone. Local Server memory admits at most 1,024 active session scopes and
rejects more; Redis scope count follows real bound sessions with TTL, not that
process-local limit. These are finite live guards, not permanent deduplication.

The reusable Connector outbox defaults to 512 full-content entries plus 4,096
compacted settled watermarks, all within 4 MiB per session scope (at most 4,608
distinct identities). It uses one atomic
JSON-KV document for the latest intent, revision, delivery ID and checkpoint;
there is no per-event log. Persist intent before HTTP. An ACK clears only the
exact matching entry and lease; an old HTTP completion cannot clear a newer
settled observation. A crash after ACK but before local persistence simply
replays. Persistence failure fences in-memory sending immediately.

One owner must serialize all outbox/KV writers. `JsonKeyValueStore`'s object
lock and atomic replace are not a cross-process transaction. Startup and any
connection generation change always fence delivery. The owner must:

1. Admit/reset and obtain a current lease.
2. Fetch **complete, authoritative** native pending state. Failure,
   cancellation or incomplete pagination must raise, never return an empty
   success list. Concurrent observations win over an older snapshot.
3. Reconcile tracked pending notices; persist resolved facts for those no
   longer native-pending. Keep settled identities/revision watermarks across
   leases; the same settled identity appearing pending again is a conflict,
   not a new revision-1 interaction. Compression may discard settled content,
   not its identity/watermark. At the identity cap explicitly degrade/stop;
   do not automatically rotate source identity or loop forever.
4. Force the current baseline dirty even when its old content/ACK stamp was
   unchanged, then drain bounded batches through the strict Host method.

P2/P4 must connect this helper to native reads/events and expose an authoritative
snapshot containing **scope, lease and the complete current notice list, even
when empty**. P5–P7 must consume that baseline atomically and reject stale
snapshot/event generations. `admit/reset` alone do not broadcast or clear an
old frontend card, and an empty baseline cannot rely on a first upsert to carry
its generation. These later integrations are not delivered by P1b-3.

Guarantees are same-live-lease ordering plus recovery through native
reconciliation and retained Connector facts. They do not cover arbitrary loss
of Connector KV/source identity, unlimited native identity reuse, permanently
offline clients or all frontend delivery. No real OpenCode service or model
operation is required by the P1b-3 offline tests.
