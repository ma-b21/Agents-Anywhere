# OpenCode read projections

The adapter uses 2.2.5 as its pinned schema/fixture baseline, not an exact runtime
version lock. Stable releases >=2.2.5 and <3.0.0 are admitted (optional v prefix
and SemVer build metadata); authentication, response validation and source identity
checks still apply. Admission does not assert every future 2.x release was tested.
Pure projections perform no I/O;
the scoped read-only runtime wires REST/SSE, bounded recovery, strict receipt
publication and provisional previews. OpenCode is registered after the three
existing Providers without starting/attaching an instance. No write capabilities
are enabled. Runtime synchronizationReady is true only while its scoped sync
exists and is neither closed nor terminal. Offline tests do not establish native
service, UI or device acceptance. See plan 13.63 for the current delivery boundary;
earlier helper-stage limitations below are historical unless restated there.

## Live calibration window

`LiveEventWindow` is a synchronous, single-event-loop ownership/fencing helper,
not the synchronization engine. Call `open()` only after the real SSE subscription
is established. Heartbeat/connection control events are handled by the caller;
other admitted events are strict-parser JSON maps with a verified native session
hint, or `None` for global/unknown changes. Admission detaches event bytes and
`pop()` returns a fresh decodable value without clearing dirty state.

Hard defaults are 2,048 events / 16 MiB total, 2 MiB per event, 1,024 dirty session
IDs, 32 registered session tickets and at most 32 clean proofs. Each token
registry independently uses `max_tickets`, so at most 64 session tokens are held
(the single inventory ticket is separate);
limits may be lowered, not raised. A second
read of a session replaces its ticket; oldest registered tickets are evicted
without erasing dirty sessions. There is no unbounded clean-session version table.
Tickets match by object identity, not reconstructed epoch/serial values.
The ticket cap does not cancel evicted reads or bound external I/O tasks; the
scheduler must enforce its own concurrency and task/resource ownership budgets.

A session event invalidates that session's ticket and the inventory ticket, not
unrelated session work. Global/unknown events, dirty overflow, disconnect, Server
reconnect or source reset invalidate all tickets and require full native rebase.
Queue or byte overflow returns `False`, discards buffered events and also requires
full rebase; it is never a clean drop. A global/dirty overflow can retain the
current event after fencing older work. Invalid JSON/scope fences then raises a
fixed error, without retaining a raw-payload exception chain.

After all native reads, matching publication receipts and source/KV checks,
`mark_session_reconciled(ticket)` may clear only that session's dirty bit. New
events while reads/publication are awaited make the ticket stale. Inventory
completion additionally requires a current inventory ticket and no dirty sessions
or session tickets. It releases remaining buffered bytes and clears runtime dirty.
An event window epoch is **not** a source generation, native replay cursor or ACK.
The caller must still fence the persistent source before publication and after
ACK, and must not interpret window completion as a business-complete inventory.
There is no background task, I/O, checkpoint or Provider registration here.
`runtime_dirty` means a **full** runtime rebase is required; `False` does not mean
`dirty_sessions` is empty or an individual session is calibrated. A popped event
and decoded maps are now owned by the consumer, not the window's byte budget.
Before asynchronously processing a popped event, capture the window epoch and
recheck it alongside the source before publication and after ACK. A disconnect
can invalidate old work even when the persistent source generation is unchanged.

### Revocable clean evidence for an overall session owner

Epoch plus absence from `dirty_sessions` is insufficient for cached snapshots:
a local event followed by another owner's successful clean produces an ABA. The
old owner must not regain authority just because the dirty bit is clear again.

`seal_session(original_ticket)` is a synchronous, once-only transfer from a
registered current **session** ticket to an original `SessionCleanProof` object.
It removes that active ticket and only that session's dirty bit; it does not
clear `runtime_dirty`, event bytes, inventory work or any publication intent.
The caller must already have joined all required native reads and strict ACKs.
The window does not itself inspect history/meta/notices or source/Host validity.

`is_sealed(proof)` requires the exact object in this window's bounded registry,
matching epoch/connected scope and no current dirty bit or active ticket for its
session. Diagnostic epoch/serial/session fields cannot reconstruct authority;
copies, foreign-window objects and restart values fail. Session events, a new
`begin_session`, global reset/disconnect/overflow revoke the relevant proofs.
Legacy `mark_session_reconciled` creates no proof; stale-ticket legacy clean or
invalidate calls cannot revoke a newer proof. Sealing consumes the original
ticket, so its later use cannot revoke the proof it was transferred into.

Clean proofs use FIFO eviction at the same configured cap as active tickets.
Eviction revokes cached evidence only, not already accepted Server facts, and
does not mark the evicted clean session dirty. This avoids a greater-than-32
inventory endlessly dirtying itself. A cache miss must trigger a fresh native
calibration, never synthesize a proof from a clear dirty bit. Reading a proof does
not extend FIFO age. Inventory-window completion may keep valid proofs; they are
not active reads and do not replace any business-complete inventory ACK.

`invalidate_session(original_ticket_or_proof)` synchronously CAS-revokes only the
currently registered owner, clears the inventory ticket and marks its session
dirty. It emits no fake event, performs no I/O and creates no task. Old/copied/
superseded tokens return false with no mutation, protecting a newer owner.
Normally other sessions are untouched; if adding dirty exceeds the existing
dirty-session cap, the established full runtime-rebase rule revokes **all**
tickets/proofs. Runtime/scheduler task cancellation and await/join remain external.

The proof API is not yet called by runtime startup or an overall session owner.
It supplies a bounded prerequisite for joined calibration and clean-state cache
authorization, not Provider enablement, RPC readiness or real-service evidence.

## Single-session receipt coordinator

`SessionReconciler` is the internal coordinator for native session detail,
process active map, inbox, pending permissions and pending forms. It requires a
verified source and an already-open window. Each read/publication await is fenced
against both the session ticket and source. It checks ID prefixes, duplicate IDs,
session scope, strict `data` envelopes, list budgets and the used active status;
it does not claim full validation of unused form/permission bodies. Pending
permission/form lists are capped at 512 each. Unknown, malformed, foreign/global
or oversized results fail rather than becoming a false empty list. A native 404
alone does not publish a missing/deleted session or complete an inventory.

For combined calibration, `reconcile(native_id, ticket=original_ticket,
guard=...)` uses the exact supplied registered ticket; it never replaces it while
waiting for its read or publication locks. Copied, stale, wrong-session or
inventory tickets are rejected. Omitting the ticket retains standalone behavior
that begins its own ticket, not authority to join earlier history/notice reads.
A guard requires an explicit original ticket, must be synchronous and return
`None`; invalid/asynchronous guards cannot start a GET or revoke another ticket.
The source/client/Host/ticket fence is rechecked after each callback too.

The coordinator retains its construction-time client, endpoint, limits and Host
objects, rejects a closed client or raw JSON budget above 8 MiB, and rechecks
normalized endpoint authorization at each boundary. Equal-valued object swaps do
not authorize old reads or receipts. A scoped Host must match runtime type/id;
its connector/type/id/sourceKey/namespace fingerprint is fixed as well. Legacy
generic Host diagnostics retain only original-object and connector/namespace
protection, not an assertion of scoped-instance authority. The future overall
runtime owner must construct this helper with its matching scoped Host.

Once reads are stable, it projects meta/source/state and publishes a frozen batch
of three units through `RuntimeHostClient.publish_runtime_notifications_strict`.
The metadata wire timestamp is `lastActivityAt`, not the RPC view's `orderingTime`.
All receipt rows must validate before any accepted unit progresses; a partial
receipt advances only its accepted units. A meta ACK may record a continuity
anchor. Known anchors are also checked **before** publication, without recording
unacknowledged facts: a changed native created timestamp fences the source before
overwriting the old AA session. No turn end is invented.

The caller supplies the same `publication_lock` used by its history and notice
publishers. Native reading does not hold it; checkpoint preparation, strict Host
send, accepted-meta anchor update and projection checkpoint ACK do. Lock order is
session read -> publication -> identity anchor. Checks run before/after acquiring
publication, after Host return **before** any local accepted progress, after the
anchor await and before returning. The omitted-lock compatibility path creates
only a local lock, never runtime-wide serialization. Callers must not invoke the
helper while holding publication or hold the identity lock while waiting for it.

Anchor recording is not atomic with event-window validation or the digest
checkpoint. If an event/object change occurs while waiting for the identity lock,
an anchor for the **previously strict-accepted immutable creation fact** may still
persist; the post-await fence rejects all projection checkpoint ACKs. An anchor
is neither current-ticket readiness nor a clean session certificate. Cancellation
and later failures leave pending intent and preserve prior accepted digests.

One runtime-owned coordinator serializes its native reads and publication; the
scheduler must separately bound queued callers and own cancellation/cleanup.
Cancellation or transport failure does not launch a replay task. Failed/stale
reads or ACKs leave pending work for native recalibration. A successful
`projections_acknowledged` covers only these three units. It does not clear the
window ticket, ACK timeline/notices, complete inventory or prove current
execution state is unambiguous. Even a successful result can become stale before
the caller consumes it; the caller must recheck the ticket/source.

`ProjectionCheckpointStore` persists a versioned, generation-scoped digest
journal before publication. Each row has an AA session hash, random attempt,
pending digests and last accepted digests for meta/source/state. A new attempt
supersedes pending digests; an older attempt cannot acknowledge the replacement.
Only explicitly accepted matching digests leave pending. There is no payload,
prompt, form body, event log or native request replay stored in this journal.

The journal is bounded to 1,024 sessions and 1 MiB. New rows may reclaim the oldest
row with no pending units, never silently evict pending work. When all rows are
pending, capacity is explicit and existing rows can still reconcile. Corrupt
owned entries (including JSON null), unreadable KV or failed writes fence source
and store without treating corruption as an empty baseline. Byte/count capacity
refusals do not change the source or partially write a row. A crash after remote
acceptance but before local ACK persistence leaves retryable pending digests;
restart/reconnect **always reads native facts again**, publishes current stable
IDs and never skips native calibration based on this journal. It is not a
durable Server database guarantee. No Runtime startup or Provider registration
calls this coordinator yet; full event scheduling/timeline/notices are still
required before enabling the Provider.

## Session facts and metadata

`parse_native_session` consumes an **inner** `Session.Info`, not `{data: Info}`.
It extracts ID, title, public directory, parent/archive facts, Agent, model tuple,
and created/updated/busy/idle/outcome. Native permissions, arbitrary metadata,
credentials, cost/tokens and configuration are not copied. It validates the
fields it uses rather than claiming to validate the entire upstream schema.

IDs and model components are limited to 512 characters; title/directory to
32,768. Titles may contain line breaks/tabs, unlike identifiers. Used timestamps
must be finite nonnegative JSON numbers within the supported UTC display range
(through 9999-12-31 23:59:59). Booleans, invalid Unicode and malformed used fields
fail with a fixed error, without preserving a remote payload exception chain.

Metadata projection uses `SourceIdentityStore.session_id` and checks the current
verified source on every call. The persistent source generation is included in
metadata and in the identity derivation; an old calibration cannot project into
the current source. Callers must still fence **before publication and after ACK**;
the pure function's check does not guard a later asynchronous operation.

Server resolution/upsert and inventory observations for OpenCode use the explicit full AA session ID,
never a native external ID alias across AA IDs. Native IDs may be reused by a
new persistent source generation; an older imported, platform or taken-over row
must not absorb the new source. Untyped legacy resolution cannot discover an
OpenCode session from external ID alone. Existing Codex/Claude/Dsh alias policy
is unchanged, including inventory aliases. Unknown new-generation inventory IDs
do not observe old rows with the same native ID; a complete scan can mark those
unobserved old rows missing, while a partial scan leaves them unchanged.
No database rows are migrated or deleted. Future AA-created
OpenCode sessions must use a Provider-persisted, source-scoped mapping to their
actual platform AA IDs, not depend on implicit Server native-ID coalescing.

### Server strict incremental timeline boundary

OpenCode `timeline.sync` (partial) and `timeline.itemUpsert` use an isolated
durable batch path. The repository rechecks the stored connector, OpenCode
runtime instance and native session binding; raw item AA IDs and optional raw
source runtime IDs are checked before legacy canonical rewriting can conceal a
mismatch. Spoofing an OpenCode source on a legacy-bound session cannot enable
the policy. The legacy Codex/Claude/Dsh append-order buffer remains unchanged.

The OpenCode path preserves unique supplied ordering slots, including a newly
discovered part before a later message. The SQL column is PostgreSQL INTEGER:
orders are restricted to 0..2,147,483,647, while revisions use positive JS-safe
integers. Lower revisions are rejected, equal revisions are idempotent only for
equal canonical Runtime state, and equal conflicting values are rejected.
Comparison includes typed JSON content (true is not 1), type/status/role/source,
hash, order and supplied native timestamps, not Server-assigned sequence/clock
fields. Higher same-state revisions persist their high water without creating a
new public session sequence; restart cannot subsequently accept a lower value.

The entire notification is validated before its projection writes, with at most
100 items / 500 KiB canonical projection JSON. This is not a new total Server HTTP
request limit; Connector strict transport still bounds the full request to 100
notifications / 512 KiB. Old pending writes are drained under the existing
session fence first; the OpenCode batch then commits directly, never enters
legacy last-arrival pending/cache, and invalidates that cache after the fence.
Already-accepted pending writes may therefore become durable even when the new
OpenCode notification is rejected. The new rejected payload is not partly applied.
No third pooled connection is acquired for the current-item read.

OpenCode complete snapshots, including empty snapshots, are explicitly rejected
at the notification and repository replacement boundaries. Per-item revisions
cannot protect deletion of absent IDs. A protected session-level rebase or
bounded manifest/tombstone protocol is still required; partial batches do not
delete omitted items. This is not complete history synchronization or Provider
activation. Canonical projection here is the existing Server model: it does not
transport arbitrary internal native metadata or directly accept internal hidden /
inProgress statuses. The OpenCode-only adapter below supplies that conversion;
startup, publication and client integration remain gated.

Session metadata revision is a deterministic content digest of projected facts. It is not
sortable, not a native execution ID, and not an ACK/checkpoint. Parent and archived
sessions are retained. `ordering_time` is derived from native updated, in UTC,
without using the local wall clock.

Agent selection stays independent of permission. Model selection encodes the
JSON tuple `[providerID, id, variant-or-null]` after `opencode-model:`; catalogs
and actions must reuse `model_selection_id` rather than split on `/` or drop the
variant. No catalog or write capability is advertised by these helpers.

## State facts and precedence

`ActivityObservation` distinguishes unknown (`None`) from empty. A caller may
set `stable_window=True` only after reconciling the subscribed event window and
successful active/inbox/blocking-pending reads. This object is not evidence that
the synchronization engine already exists or that separate REST reads are atomic.

With incomplete activity/window evidence, status is `disconnected` with
`opencode_state_uncertain`, no fabricated execution error or completion. Otherwise
the priority is:

1. Blocking pending interaction → `waiting_approval`.
2. Process active, **busy present with no idle**, or **busy newer than idle** → `running`.
3. Nonempty inbox → `pending` (even after a historical failure).
4. Busy/idle millisecond tie, or an outcome without an idle anchor → uncertain.
5. Anchored failed outcome → `error`, with a fixed safe summary, not raw provider
   error text/body. Anchored success/interruption or a never-started session → idle.

`/active` describes only the selected process. An absent entry cannot erase a
newer busy stamp or resolve equal timestamps. `activityCalibrated` and
`stateCalibrated` are separate: complete reads can still leave execution ordering
uncertain. State has no fabricated turn/execution ID and does not end execution
from a single step event. The later engine must invalidate these facts on a
disconnect/window change and must not let a stale projection overwrite newer
events or pending work.

## Timeline identity and representation

`project_native_message` projects one native message without caching history or
performing I/O. The caller supplies a source-verified scope, first ordering slot
and positive monotonic revision. `message_item_id` is shared with the later live
adapter: scope/session + native message ID + part kind + part key, never text
deduplication or a fabricated execution ID.

In the pinned normal writer, text and reasoning have **independent** ordinal
counters starting at zero per assistant. Tools have native IDs and do not consume
either counter. History `content` interleaves all three kinds; its global array
index (and the database part ordinal) is not the event ordinal. For example,
`[reasoning, tool, text, reasoning, text]` maps to
`reasoning:0, tool:id, text:0, reasoning:1, text:1`.

The fixed source paths/blobs are recorded in the protocol sources manifest:
`runner/publish-llm-event.ts` L146–168/231–276 creates the independent counters;
`message-updater.ts` L291–317/382–394 interleaves the parts; `projector.ts`
L271–300 and `history.ts` L93–122 store/read a global part ordering. This is a
normal pinned-writer rule, not an unconditional guarantee for arbitrarily
rewritten legacy history. Publisher duplicate-tool checks do not make tool IDs
unique by REST schema or database constraint. Duplicate IDs in one projected
assistant are rejected explicitly, not silently merged.

User, assistant text, reasoning, generic tool lifecycle, system/synthetic/skill
text, idle/selection markers and compaction use canonical AA items. Idle/step
markers never alter current session status or manufacture `turn.end`. Tool names,
inputs and text output are detached; arbitrary native metadata and raw provider
error bodies/messages are not forwarded. Tool failures use fixed safe summaries.
An assistant root is explicitly hidden when there is no error/gap; its stable ID
allows a newer retry projection to hide an old failure card instead of leaving it
permanently visible. Reasoning can be complete while later assistant text streams.
`time.streamed` ends the response text/reasoning but does not settle tools or end
the session: the pinned runner flushes fragments and records streamed before
joining outstanding tools. It is validated separately from `time.completed`.

Representation budgets:

- 1,024 parts per message, plus one reconciled root.
- 96 KiB detached content, 128 KiB complete serialized item.
- 2 MiB serialized items per projected message, including metadata/source overhead.
- JSON depth 128 and 65,536 visited nodes per detached content.
- At most 128 user attachment descriptors; no base64, source paths or file URI is
  exported or fetched. Actual attachment transfer belongs to P4.

Oversized items get an explicit partial placeholder at the same stable item ID.
Aggregate/count overflow or unknown types produce a partial root, never a
supposedly complete truncation. Tool file output remains native-only. Native shell
messages currently get `unsupported_message_type`, not an invented command result.
Attachment count overflow with empty text has a visible fixed notice, not an
empty message. Callers/UI must also preserve and display all partial metadata;
attachment descriptors alone are not completed file transfer or preview support.
`complete` means **representation only**: it is not pagination completion, a
stable event window, execution completion, an ACK, or permission to delete older
items. Partial gaps must survive publication and must not trigger a retry storm.

Callers must persist stable order slots and monotonic revisions, fence around
publication/ACK, reconcile stale roots/parts after authoritative native changes,
and apply oversize cooldown/explicit refresh. A raw array index cannot serve as a
cross-message append cursor while earlier streamed messages are still growing.
The helper provides no such scheduler, checkpoint or cache on its own.
Text parts have no per-part completion timestamp in history. Before a streamed
or completed fact exists, the live adapter must preserve stronger observed part
terminal facts rather than blindly overwrite them with a weaker history status.

## Persistent message-block index

`TimelineIndex` is an internal, explicit-path SQLite sidecar with one synchronous
owner per runtime. Construction does no storage I/O. It is not registered in the
runtime start path. `initialize(verified_source)` is required before normal use;
only that method may rotate an already validated old generation to a verified new
one. Normal operations reject a source generation different from the binding.
Callers still own event-window/source fences before publishing and after ACKs;
a persisted index revision is an allocation high-water mark, not an accepted
Server receipt or proof of a complete native read.

The small JsonKV binding carries version, source generation, random incarnation
and revision floor. SQLite must match it. Missing one side, malformed owned null,
schema/row corruption, incarnation mismatch or a database revision below the
floor fences the source. The same namespace is never silently rebuilt empty.
Every operation rechecks the persistent binding; a changed binding cannot be
overwritten from the in-memory cache. This is not a multi-process CAS/ownership
protocol: callers must enforce the single-owner lifecycle.

Message slots/revisions commit to SQLite first, then the floor commits to JsonKV,
then the API may return success. An interruption between those writes permits
only a same-incarnation database-ahead floor repair on reinitialization, never a
rollback. Failed bootstrap preserves its partial file. A generation rotation
interrupted between the two stores fails closed; it is not automatically retried
as a fresh empty index. No native files/history are changed by this module.

`begin_layout` replaces the sole staged scan and issues a random scope ticket.
`append_layout_page` stores at most 100 hashed native message IDs per call, not
message bodies. `finish_layout(complete=True)` must be called only after a full
ascending native traversal and caller fences. It allocates message blocks only
after verifying that known IDs are an ordered subsequence of the saved layout
and unknown IDs occur only as an observed suffix. Cross-page duplicates,
reordering and middle insertions are explicit layout errors. Omissions do not
delete mappings or reclaim slots; a returning message uses its old block.
Start a new fenced scan after restart; do not resume a stored ticket as a native
snapshot/replay cursor.

Each block reserves 1,026 order positions, within Server's signed int32 range.
The index is bounded to 1,024 sessions, 100,000 saved messages and 100,000 staged
IDs, a 63 MiB main file and a separate 64 MiB DELETE rollback-journal allowance.
There is no WAL or persistent-slot LRU. Capacity refuses new identities but keeps
existing mapping reads and revisions usable where no further disk growth is
needed; actual storage exhaustion can also prevent writes. Busy is retryable only
with caller backoff; storage/corruption failures fence publication. Error strings
and exception chains do not expose underlying paths or storage errors.

SQLite schema v2 adds the part facts described below; the small JsonKV binding
format remains v1. Initialization validates the entire v1 database before adding
the table and moving both schema versions in one transaction. Interrupted DDL
rolls back to usable v1; older code cannot read v2 and fails closed. Generation
rotation removes parts before message rows under enforced composite foreign keys.
`TimelineIndex` itself does not assign part slots or acknowledge publication;
`PartLedger` owns part preparation. Neither module publishes history, stores
payloads or clears dirty flags.

### Hash-only complete-layout absence evidence

SQLite schema v4 adds `layouts` and `presence`. Exact v1/v2/v3 schemas are
validated before transactional migration; old message, part and receipt facts
remain unchanged, while the new tables start empty. A migrated session has no
absence evidence until a fresh complete scan. The JsonKV binding format stays
v1. Generation rotation deletes presence before layouts, then receipts/parts
before messages and sessions. No original native message ID or body is stored.

`begin_layout` immediately revokes this session's in-memory capability and
transactionally removes its previous layout/presence, even if the new scan later
fails. Other sessions keep their evidence. Successful `finish_layout` records
every known message as present or absent in the new complete layout, without
removing/reusing message or part slots. Empty complete sessions also occupy a
session/layout entry and count toward the 1,024-session limit. Initialization
checks exact schemas, foreign keys, bounded rows, revision/count/boolean values
and full presence coverage for sessions with a layout; legacy sessions without
one must have no presence rows.

`missing_message_page` requires the current index instance's **original**
`LayoutCommit` object, granted only after both the SQLite commit and KV floor
write succeed. Generation, incarnation, AA session, revision and observed count
must also match. Copies, previous-instance/restart objects, reinitialization and
new scans cannot authorize reads. The registry has at most one capability per
saved session. Failure is not interpreted as an empty page. Pages contain only
native-message hashes and stable first order positions; hash-keyset pages have
at most 1,000 rows, and an `after` cursor must be an absent member of this exact
layout. Missing hashes are never fabricated into requestable `msg_*` IDs.

This is first-pass layout evidence only, not permission to publish a deletion.
The caller must still finish the second native traversal with the same ID
fingerprint/count and retain the original source/window fence. The dedicated
ledger, planner, receipt and two-pass history publication layers below enforce
those additional requirements before hiding existing AA cards. Disk presence
itself is neither Server acknowledgement nor a long-lived snapshot; the index
layer alone does not publish tombstones or clear dirty.

### Whole-message hash-only hidden preparation

`MissingMessageLedger.prepare` resolves one absent hash under the current
instance's original layout capability, checks the persisted layout header and
target presence/message row in the same transaction, then validates every saved
part. The constant-time capability/target check is not a full-session audit:
the later coordinator must enumerate through the fully validating page API and
hold the index-wide history lock. Publication still requires the completed
second native traversal's matching ID digest/count and original window ticket.

The dedicated `PreparedMissingMessage` carries source generation/incarnation,
AA session, message hash/base, layout revision/original capability and new part
revision. All saved AA item IDs/order positions remain unchanged. Parts must
start at root slot zero and fit the existing message block. Hash-only data
cannot rederive the native root ID; no such verification is claimed. If there
are no saved parts, preparation returns `None` without inventing a root or
reserving a revision. Otherwise every saved part, including already hidden
ones, becomes an empty `system/done/system` item with `hidden=true` and
`partial=false`, sharing a new revision. Reappearance uses the existing native
PartLedger path to restore original IDs/slots at a newer revision.

`canonical_missing_item` validates shape only, not arbitrary hide authority.
Its source contains real native session scope, runtime/runtime ID,
`itemType=removedMessage` and a derived tuple of kind/message hash/AA item ID.
There is no native `itemId`. The Host serializer preserves that omission only
for this exact OpenCode shape; normal OpenCode and other runtimes retain their
existing fallback behavior. Missing hashes never become fabricated `msg_*`
values. Content contains no previous text/tool body. All construction and
budget checks precede part updates; SQLite commit then KV floor must succeed
before returning. Existing pending/accepted receipt facts are not modified.

This unit does not publish, create tasks, store payload replay or clear dirty.
The existing native-ID planner/journal reject the new prepared type. The
dedicated plan/receipt path below remains separate from history publication.
The preparation-only Server model roundtrip validates compatibility, not accepted
delivery; actual strict HTTP receipt integration is described later.

### Dedicated missing-message plans and receipt facts

`plan_missing_batches` accepts only the dedicated prepared type. It checks
internal provenance consistency, a valid hash/base/revision, exact empty hidden
content, unique ascending IDs/orders within one message block and the precise
`removedMessage` source without `itemId`. It reconstructs detached fixed-shape
wire values; arbitrary caller content is not forwarded. A copied but consistent
layout may pass this pure shape validator: this is not index authority. The
native planner retains all its existing root/native-ID checks. Both validators
share only the bounded records-to-batches encoder: at most 100 items and 500 KiB
per timeline notification, 512 KiB per complete strict request and 4 MiB total
frozen plans. Every timeline scope remains `complete=false`.

`MissingMessageReceiptJournal` has its own identity-based in-memory attempt and
no replayable persisted payload. It shares the existing part/receipt tables and
per-item CAS validation with the native journal. Both prepare and ACK resolve
the **original index capability**, current target absence/base and the entire
saved part set, including facts in other batches, inside the same transaction.
A copied capability or incomplete/changed saved set cannot gain authority from
the pure planner. Native restoration and cross-journal new intents supersede old
ACKs in either direction; previous accepted facts are retained until a newer
strictly accepted unit replaces them.

Receipts are validated as a whole before mutation, then checkpointed per
accepted notification. Rejected units retain pending intent; partial success is
not whole-message success. A valid batch is consumed once, including rejection.
`None` means stale, while an empty accepted set means all units were rejected.
Storage/protocol/source errors retain typed failure semantics; bad receipts and
failed storage writes abandon the owned attempt. SQLite then KV floor must
succeed before success returns. Reinitialization never restores active attempts
or authorizes stored payload replay. The publication coordinator still owns source
and original window fences, locks, bounded scheduling and fresh native rereads.
This journal layer itself performs no network/history read or dirty clearing.

## Persistent part slots and removal tombstones

`PartLedger.prepare_message` requires a previously committed message block and a
canonicalizable `MessageProjection`. It validates the exact source/runtime/native
message, unique leading root, unique IDs/orders and a strict completeness boolean.
A complete representation cannot contain partial items. The root occupies slot
zero; known parts must form an ordered subsequence of prior slots and new IDs
may only be appended. The input array index, supplied order and next-order hint
are not durable part-slot allocators. Removed slots are never reused.

The SQLite `parts` table uses the AA session plus hashed native message as a
composite foreign key, never implicit rowid. It stores only the stable item hash,
slot, canonical digest excluding revision, latest preparation revision and hidden
fact. It stores no raw native tool ID, body, file path or replayable notification.
There are at most 250,000 part identities and 1,026 cumulative slots per message,
including its root and removed parts. The 63 MiB main-file cap can be reached
before the row ceiling; no simultaneous full-capacity guarantee is made.

Only a complete, caller-fenced native representation can hide absent saved parts.
For each missing row resolved in the current AA/native message scope, preparation
returns a same-ID/same-slot higher-revision system tombstone with empty text and
`opencodeProjection.hidden=true`. Already hidden missing parts are returned again:
local digests are not evidence of Server receipt, especially after a reconnect.
A reappearing part returns at the original slot with a higher revision. Partial
representations never hide absent rows. Layout/capacity failure rolls back all
updates, including removal decisions, instead of partly hiding existing content.

Each prepare reserves a fresh global revision and commits slots/digests/hidden
facts before the JsonKV revision floor and before returning. A database-ahead
crash can repair its floor at initialization; it cannot justify replaying old
payloads or skipping native reads. `PreparedMessage` is bounded to 1,026 items,
128 KiB per canonical item and 2 MiB for the whole serialized list, **including
historical tombstones**. Existing identities may still update/hide at identity
capacity; physical disk exhaustion can stop all writes. These facts are not an
ACK journal, live cache, complete inventory, or authority to clear window dirty.

## Canonical timeline wire adapter

`canonical_timeline_item` is a pure, explicit OpenCode-only conversion. It checks
the verified source, AA/native session, runtime ID, generation, stable
`message_item_id`, kind/key and type/role pairing. It preserves item ID, revision
and order, rejects fabricated turns and unknown statuses/types, then maps internal
`inProgress` to `running` and `hidden` to `done`. This does not allocate part slots,
send notifications, acknowledge receipts or make a projection authoritative.

Server's current content field retains structured JSON; its item/source models
do not retain arbitrary runtime metadata. The adapter therefore reserves this
content member, refusing an input content object already containing it:

```json
"opencodeProjection": {
  "version": 1,
  "sourceGeneration": "<verified generation>",
  "hidden": false,
  "partial": true,
  "gap": "unsupported_part_type"
}
```

`hidden`/`partial` are strict booleans. A gap is required only for partial items
and is one of the fixed projector gap codes, never a raw native error. For
`canonical_timeline_item`, a hidden item must be the empty, nonpartial system
assistant root. It is a
same-ID update clearing an old error root, not omission, deletion or a secrecy
boundary. An otherwise empty partial item gets the fixed visible native-client
fallback. Arbitrary metadata and extra source fields are not copied.

`canonical_hidden_item` separately creates removed-part tombstone wire shapes.
It validates shape, not permission to hide arbitrary item IDs: `PartLedger` must
first resolve the saved ID under the current source/AA/native message scope and
require a complete fenced read. It uses the existing native message source,
`itemType=removed` and a derived `[removed,itemID]` tuple; deleted tool IDs/bodies
are neither persisted nor reconstructed.

Only finite, bounded JSON is deep-copied before hashing. The canonical status and
content (including visibility/partial facts) determine the recomputed hash;
the generic hash helper is not used as JSON validation. The complete converted
item is rechecked against 128 KiB. Native message ID, part kind and JSON
`[kind,key]` tuple use existing source `itemId`, `itemType`, `derivedKey` fields.
Raw `runtimeId` remains in the Host wire source for the existing handler scope
check, but Server does not persist that extra field. The immutable session binding,
not that discarded field or a content flag, authorizes the runtime scope.

Offline cross-project tests run the real adapter in a separately configured
Connector dev interpreter, then ingest its actual JSON with Server's real handler
and temporary SQLite. Set `OPENCODE_CONNECTOR_TEST_PYTHON` and explicit isolated
Connector storage paths to enable them; they skip without the interpreter option,
and never install Connector dependencies into Server or contact a native service.

The three clients do **not** yet consume this block. Filtering/partial display is
an explicit registration gate, not delivered by JSON persistence. Android must
also remove already projected cards with the same incoming hidden `sourceItemId`:
filtering new hidden input before merging would leave cached old errors visible.
Future acceptance must cover live failed→hidden, cold restart, higher-revision
replacement and partial fallback on all three clients. Old Runtime behavior is
unchanged.

## Bounded timeline request plans

`plan_message_batches` eagerly validates one `PreparedMessage` and returns a
bounded tuple of frozen `TimelineBatch` values, each holding immutable request
bytes and a per-notification tuple of item ID/revision/ledger-digest references.
All input is checked before any plan is returned. `notifications()` decodes fresh
Host input objects; later caller/Host mutation cannot change the frozen bytes or
receipt map. Plans are memory-only: they are not an outbox, an ACK, permission to
hide an arbitrary ID, or a payload to replay after restart/reconnect.

Scope, root identity, fixed message-block alignment/range, unique ascending
orders, revision, canonical kind/type/role, content hash, generation and visibility
shapes are rechecked. Missing-part counts must match; incomplete representations
cannot contain removed-part tombstones. These checks do not replace authoritative
ledger provenance or the caller's source/window fences before sending and after
receipts. A hidden normal root and a hidden removed part remain distinct cases.

Every notification is `timeline.sync` with `complete=false`, even when the native
**message representation** is complete. No plan asks Server for an unprotected
whole-session replacement. It preserves IDs, part slots, revisions and explicit
hidden/partial content. A notification holds at most 100 items, and its serialized
UTF-8 item list plus 256 bytes per item must fit 500 KiB. The conservative allowance
covers pinned Server nullable timestamp/source defaults; cross-project tests
validate actual expanded `TimelineItemIn` objects and the real budget validator.
The full strict request, including scope and JSON envelope/escaping, is limited
to 100 notifications / 512 KiB and passes the existing strict validator. One
message has at most 1,026 items / 2 MiB; all frozen request bytes together are
capped at 4 MiB. Chinese text and escaped characters are counted as encoded bytes,
not characters. Failure returns no partial plan and changes no storage.

The planner sends nothing and does not perform fairness/coalescing across
sessions, enforce a runtime's in-flight task count, acknowledge delivery or clear
dirty. The later scheduler must send at most one bounded request at a time and
yield between batches. Current cross-project planning tests exercise Connector
plans directly through Server models/handler with isolated SQLite. The separate
Host-content tests below additionally exercise its actual notification boundary.

Independent review found recursive turn-key cleanup changing legal tool arguments
without updating content hashes. The OpenCode strict Host and explicit
`runtime=opencode` Server dispatcher now preserve and detach opaque JSON **only**
at `timeline.sync`'s `items[*].content` and `timeline.itemUpsert`'s `item.content`.
This keeps legitimate nested `turnId`/`turn_id` arguments, lists and arbitrary
JSON values intact. Other fields, including item/source/metadata control fields
and other objects named `content`, retain their existing recursive cleanup.
Missing content is not invented, malformed item containers are not normalized
into valid input, and strict Host JSON/budget checks still precede the exemption.
The raw runtime opt-in does not authorize a session: actual handler/repository
immutable binding checks still reject spoofed legacy sessions. Ordinary channels,
other Runtimes, notices and dedicated `session.turnEnded` semantics are unchanged.
Separate tests cover real scoped Host→Server dispatcher/authenticated HTTP→SQLite
tool input and matching hash round trips. This closes that content-cleaning gate,
not the remaining scheduler, native calibration or receipt-journal requirements.

## Persistent timeline receipt journal

`TimelineReceiptJournal` extends the owned `TimelineIndex` database to schema v3
with a `receipts` row per existing part, foreign-keyed to its hashed item identity.
It stores only pending attempt/batch hashes and pending/last-accepted item
revision/digest pairs. It shares the existing part count, main-file limit,
source generation, incarnation and DB-then-KV revision floor. Versions 1 and 2
must be fully validated before an atomic migration; the KV binding stays v1.
Pending fields are all present or all null, as are accepted fields. Revisions
must not exceed the current part revision; equal revisions require equal digests.

The journal plans one prepared message internally, verifies its entire map
against the current ledger, persist all intents atomically and return one bounded,
memory-only attempt with its frozen batches. Only the original active object in
that journal instance may acknowledge a batch; a new prepare, restart or abandon
invalidates the old capability. No payload or raw native identifier is stored.
Restart recovery re-reads native facts rather than reconstructing network input
from this journal. At most one attempt / 4 MiB of planned bytes is retained.

All indexed receipt rows must validate before any item changes. Each accepted
notification advances only its mapped items; rejected units remain pending.
Before committing, the same transaction rechecks token/batch, scope and current
ledger revision/digest/order. Stale responses cannot clear newer intents. A batch
response is consumed once; the result identifies accepted notification indices,
not whole-message/session readiness. Abandon only releases memory; it never
converts pending disk rows to accepted facts. Source/window fences and network
serialization remain the later coordinator's responsibility.

Here **accepted means the existing strict Server handling/admission receipt**.
The generic contract does not guarantee durable database commit, frontend
delivery, native message completeness or deletion authority. The current
OpenCode-specific timeline handler does await direct persistent writes rather
than the legacy buffer; that path-specific implementation fact does not upgrade
the generic receipt contract. In particular, persisted accepted digests
must not suppress native re-read/republication after Server reconnect or restart.
The journal neither clears a window ticket nor sends network requests or enables
the Provider. The isolated journal implementation has passed tests and independent
review; native reading and actual publication remain separate integration work.

## Single-message strict publication coordinator

`TimelinePublisher` joins `MessageProjection` -> `PartLedger` ->
`TimelineReceiptJournal` -> the actual matching scoped `RuntimeInstanceHost`.
It performs no native reads, starts no background tasks, and does not subscribe
to events or mark a session ticket reconciled. The caller must already have read
native facts under the **original** session `WindowTicket`, committed a complete
message-block layout, and supply the runtime's publication lock. Acquiring that
lock is an await: the original verified source and ticket are checked after
acquisition before any ledger/journal preparation, not replaced with fresh ones.

The publisher re-prepares local facts and intent on every call, sends only one
bounded request at a time, then checks source/ticket and all five Host binding
fields (connector/type/id/sourceKey/namespace) before recording its fully
validated indexed receipt. It checks again after the commit and after yielding
between batches. A stale source, event, reconnect, changed part ledger or swapped
scoped Host cannot authorize an old response. The lock covers this message;
cross-session fairness, bounded caller task admission and sharing it with other
runtime publishers remain later integration requirements, not claims made here.
An optional synchronous read guard must return `None`; it runs before/after lock
acquisition and at each publication boundary, including **before** receipt ACK.
Non-callable, asynchronous or non-`None` guards are rejected rather than treated
as executed authorization. The source/Host/ticket fence is rechecked after the
callback as well. Standalone native publication remains compatible without a
guard; history always supplies one tied to its original read.

`MessagePublishResult` reports planned/sent request counts, planned/accepted item
counts, the message revision and representation completeness. A partial receipt
records its accepted units and stops before any further batch; rejected and
unsent items remain pending. `fully_accepted` is independent of representation
completeness and is never whole-session readiness. Errors do not replay payloads;
network/Host errors are sanitized, while cancellation propagates through lock,
network and inter-batch yield points. Finally abandons only the original attempt
by identity, releases memory/lock and never clears pending disk facts or dirty.

Offline cross-interpreter tests pass actual Publisher/scoped Host requests into
authenticated Server HTTP unchanged and return the original Server response to
the child's Host and journal. They cover both successful writes and immutable
native-binding rejection; all data is synthetic and no native service is run.
This proves that isolated publication boundary, not native history/SSE recovery,
default Provider readiness, frontend rendering or a complete synchronization.

## Bounded two-pass history reader

`HistoryReconciler` reads the pinned native message pagination with the original
source and session `WindowTicket`, then uses the existing scoped publisher. The
runtime supplies an **index-wide** history lock shared by all staging scans and a
different shared publication lock. Ordering is history -> publisher publication;
the caller must not hold publication while invoking history. It must separately
bound callers/tasks and own subscriptions, retries and scheduling.

The first pass begins at `cursor=None`, requests `limit=100`, validates message
IDs and stages only their hashes. Only exhaustion of a valid terminal cursor
under the original source/window permits `finish_layout`. Interrupted/cancelled
staging is not a complete layout and can be replaced by the next `begin_layout`.
The second pass starts over, projects/publishes one message at a time, verifies
strictly increasing persisted message blocks, and incrementally compares the
ordered stream of fixed-width (32-byte) native message hashes and its count with
the first pass. This proves **only equality of ordered IDs/counts**, not a native
transaction, stable message bodies/timestamps, event replay or delivery.

Each pass independently caps pages at 1,000 and messages at 100,000, rejecting any
page above 100 entries. Client limits above 8 MiB per raw response, 1,000 pages or
100,000 items are rejected at construction and each read boundary. Smaller client
limits still apply. The reader retains bounded pages (which may transiently
overlap at a page transition) and a single message projection/publication plan,
not all history bodies. Both client pagination wrappers explicitly close their
inner generators; normal completion/early return frees retained rows. Cancellation
closes generators/HTTP and releases owned locks; the exception traceback can
retain locals until cancellation scheduling cleanup, without accumulating a log.
The client remains owned by the caller and is not closed by this helper.

`SourceIdentityStore.assert_endpoint` is a read-only check of the original
verified source and normalized client origin against the calibrated target. It
does not compare credentials, recalibrate, change storage, or add a network probe.
It runs before/after native awaits together with source and window checks; the
publisher independently fences every strict await/receipt. The history reader
also retains the original client, endpoint and limits **objects** from
construction and rejects replacement or a closed client. Its synchronous guard
checks those objects and the original layout capability inside the publisher,
before ACK, not merely after publication returns. Equal-valued replacements do
not authorize old responses.

`HistoryReadResult.layout_messages` counts the committed first pass;
`observed_messages` counts second-pass messages reached and validated;
`attempted_messages` counts publisher calls; `published_messages` counts messages
whose entire request set received accepted receipts. `accepted_items` includes
accepted portions of a partially rejected message. Partial receipts return
`read_complete=false` immediately without loading later pages. Native pagination
or final fingerprint mismatch raises a typed incomplete error; invalid projection,
index or calibration preserves its typed error; Host errors are sanitized and
cancellation propagates. No automatic payload retry occurs. Previously accepted
prefixes remain accepted after a later failure, but never authorize a clean ticket.

Only after legal second-pass EOF and identical ID digest/count may the reader
enumerate the current layout's hash-only missing candidates. It keeps the
index-wide history lock and original ticket through enumeration/publication.
Each page performs the index's full saved-layout audit; each hidden preparation
and ACK transaction separately rechecks the original capability, target absence
and complete saved-part set. No native message ID is recovered or invented.

`MissingMessagePublisher` exposes only `publish_missing`, sharing the private
fenced strict-send core and publication lock with native publication. It requires
a synchronous guard certifying the completed second pass plus the original
client/endpoint/limits/layout/ticket. A first-pass `LayoutCommit` alone is not hide
authorization. Zero-part candidates return `None`, allocate no item revision and
send nothing. Saved parts use the dedicated ledger/journal and same IDs/slots;
their fixed-empty `removedMessage` source omits `itemId`. Repeat disappearance
gets a new revision; native return restores the same IDs/slots through PartLedger.

Missing enumeration caps at 100 pages of at most 1,000 candidates and at 100,000
candidates total. Only `next_cursor is None` completes it: a nonterminal page at
the cap raises incomplete, never silent success. Every candidate, including a
zero-part skip, yields and rechecks the original guard; the final candidate/yield
and terminal return are checked too. `missing_candidates` counts visited hashes,
`attempted_missing_messages` counts nonempty prepared/publication results,
`published_missing_messages` counts fully accepted ones,
`skipped_missing_messages` counts zero-part results, and `accepted_missing_items`
includes accepted portions of a partial missing message. These are independent
of all existing present-message counters and representation completeness.

`read_complete=true` requires legal terminal exhaustion in both passes, matching
ordered IDs/counts, terminal missing enumeration and complete receipts for all
observed and nonempty missing messages. Partial missing receipts return false
immediately, preserving accepted units and pending rejected/unsent intent; no
automatic retry occurs.
`representation_complete` independently summarizes only projections visited; a
true value on a partial read says nothing about unread messages. Even both true
are not whole-session readiness. All wire updates remain `complete=false`, and
this helper never clears dirty/window tickets or reconciles notices.

Offline tests send actual two-pass history -> scoped Host strict requests unchanged
through authenticated Server HTTP and return the original receipts, covering
whole-message disappearance, same-ID/slot restoration and immutable native-binding
rejection. Synthetic REST responses do not establish native transactional snapshot
semantics, SSE recovery, frontend rendering or real-service E2E readiness. The
reader never emits `complete=true` timeline replacement or clears dirty. Overall
history/meta/notice ownership, recovery/fair scheduling, complete session inventory
and frontend hidden/partial consumption remain Provider gates; it stays disabled.

## Explicit live subscription and dirty-window ingress

`OpenCodeClient.event_subscription()` is an async context manager whose entry
completes only after a successful HTTP response and validated SSE media headers.
It yields the bounded native iterator, explicitly closes the parser and response,
and leaves the client itself caller-owned. `events()` remains a compatible
iterator and closing it closes the whole nested stream. Native stream transport
errors are sanitized inside the reading generator before crossing the context
manager boundary, so `__aexit__` cannot reattach a private httpx error as context.
If response cleanup also fails, the original cancellation/body error takes
precedence; normal-exit cleanup failures are sanitized. Cleanup never turns a
cancelled subscriber into an ordinary transport failure.
EOF remains a typed stream-ended error, not successful completion or replay.

`LiveEventSubscriber.run()` is explicitly awaited or task-owned by the runtime;
it creates no tasks, retries or queues beyond the existing bounded window. All
subscribers of one window must share the runtime subscription lock for the entire
connection lifetime. A cancelled/invalid waiter does not own the window and must
not close it. After acquiring, original source/endpoint and budget validation
must pass before closing the old window and taking ownership. The new window
opens only after actual validated subscription entry and another source check.
Every event-read and explicit scheduling-yield boundary checks the original
source and normalized origin. A 2 MiB hard frame ceiling applies even if the
client configuration is widened; smaller client limits remain effective.

The initial native event must be `server.connected` with exactly empty `data`;
it does not replace an already-issued ticket. A repeated connected control
requires full rebase without reopening the window to certify old facts. SSE
comments are parsed as comments, not invented heartbeat events. Only ten exact
execution/step/text/inbox event names with shapes evidenced by the pinned
fixtures may use top-level `data.sessionID` as a local invalidation hint. The
hint must satisfy the native client's requestable session-ID rules. Other events,
future names, forms, invalid/missing hints and non-session scopes are global
invalidations; neither durable aggregate IDs nor location paths infer a session.
This is deliberately not a complete event-to-timeline or pending-notice adapter.

Events only enter the existing bounded `LiveEventWindow`. They do not directly
construct timeline text, publish strict requests, acknowledge anything, or clear
dirty. Overflow promotes full rebase and may continue receiving bounded events.
Every frame explicitly yields, including when multiple frames share a single
HTTP chunk. All owned exit paths close the window, discard its retained queue
and invalidate previous tickets; cancellation propagates and no reconnect is
scheduled by this helper.
The HTTP stream and owned response registry are closed immediately; HTTPX's
nested async generator objects may remain briefly until event-loop finalization.
No claim is made that every Python response reference vanishes without scheduling.

Only the subscriber owns window `open/close`; other components may request a
runtime rebase. On **source replacement**, the later runtime owner must first
invalidate the window, cancel and await the old subscription, then establish a
validated new subscription before native calibration reads under the new source.
An idle stream cannot notice an in-memory source change until another event or
timeout; its old `connected=true` must never authorize new-source reads. This
owner lifecycle and recovery/fair scheduling are still integration gates, not
delivered by this isolated helper. No real service subscription is run by tests.

## Read-only native pending projection

`PendingNoticeReader.read(native_session_id, ticket=original_ticket)` uses the
bounded native client's permission and form GETs sequentially. It checks the
original source, normalized endpoint and session ticket before reading, after
each HTTP await and after its final scheduling yield. It never issues a fresh
ticket to certify an older read. It also retains the original client, endpoint and
limits objects, rejecting equal-valued swaps and a closed client. Its optional
owner guard must be callable, synchronous and return `None`; an accidental
coroutine is closed and rejected, not interpreted as executed authorization.
After the callback it rechecks the original source/objects/ticket, so synchronous
callback invalidation cannot permit the next GET. The two GETs are not an atomic
native snapshot.

Each response must be exactly `{data: list}`. All entries must have the requested
session scope, valid bounded permission/form IDs and no duplicates within kind.
`global` forms cannot be bound to an arbitrary AA session. A malformed tail or
cross-session entry rejects the entire result, not a silently filtered baseline.
Native responses are capped at 8 MiB each, combined pending entries at 512 and
combined resource/field components at 8192. Native action/title/resource strings
and field key/type strings are valid UTF-8, at most 32768 bytes, and may be empty
or multiline. Fields must be a nonempty list of objects with unique keys. This
is basic bounded shape validation, not full interpretation of native schemas.
The remaining combined notice budget is checked before projecting form entries,
so the implementation does not temporarily construct 1024 notices then reject.
Native REST body errors are sanitized before crossing HTTP cleanup. Cancellation
and already-observed protocol/header errors take precedence over ordinary close
failures, while normal-exit cleanup errors are fixed safe transport errors.
HTTPX closes on EOF before JSON decoding; a not-yet-observed JSON error cannot
take precedence over an earlier EOF close failure.

The P2 fallback wire is fixed: `type=notification`, `status=open`, `actions=[]`,
`responseRequired=false`, `blocking=null`, `interactionType=null`; source contains
only `runtime` and `runtimeId`. Titles and instructions are static and ask the
user to handle the pending request in native OpenCode. No native title, message,
resource, metadata, URL, field definition or hidden/default value is forwarded,
persisted or executed. Unknown/external field types remain read-only and no URL
is fetched. Only bounded ID hashes and allowlisted kind/generation/readOnly flags
are public. Permission raw data is released before the form GET; the result
holds frozen public JSON bytes, omits them from repr and returns fresh values
from `notices()`. Raw responses are not retained by the reader.

`pending_notice_id` hashes an unambiguous tuple of AA session, kind and native
request ID. Source generation is already part of the AA session identity. P4
must share this encoder and upgrade only a still-pending/open notice at the same
ID, using outbox-assigned revisions; a settled native identity reappearing is
still an identity conflict, never permission to choose a new ID. The reader's
revision 1 is a template, not a revision allocator or receipt.

This helper does not send notice requests, create tasks, write KV, clear dirty
or certify noticeSnapshot readiness. Reliable outbox coordination is separate.
No typed form or native permission reply/cancel is enabled by this projection.

## Fenced single-session reliable pending delivery

`NoticeReconciler` owns one session/source-scoped `ReliableNoticeOutbox` and joins
the native reader to the actual matching `RuntimeInstanceHost` dedicated notice
channel. There is no legacy ingest/fallback publication. It creates no tasks,
retry queue, owner cache or runtime. The future runtime must bound owner count,
waiting tasks and persisted key lifecycle, and use exactly one owner per key.
Keys hash a tuple of Host namespace, runtime ID, source generation and AA session;
scope fields match the Host's real binding. Full Host binding, original source,
normalized endpoint, original client/endpoint/limits objects, open-client state
and original session ticket are checked, not re-created. These checks also run
after every actual delivery Host await, before returning receipts for checkpoint;
admit/reset/upsert responses from changed clients cannot advance outbox state.

The caller provides distinct locks. Ordering is session/reconcile -> outbox
internal send -> runtime-wide publication. Callers must never hold publication
while invoking reconcile. A cancelled or invalid session-lock waiter has no
attempt ownership and cannot revoke the running owner's state. Validation must
pass after acquiring before starting admit/reset or changing outbox readiness.

Each run admits/resets its scope before reading the two native pending GETs.
Each sender checks original attempt identity before/after publication-lock
acquisition and after the actual Host await, before returning a receipt to the
outbox's CAS checkpoint. Native reading also accepts a per-call owner guard so
independent `invalidate()` during the permission GET blocks the subsequent form
GET, even if the event window has not changed. Invalidating is IO-free, revokes
both in-flight attempt and last snapshot ticket, and invalidates outbox readiness
under its RLock. It cannot retract a request already accepted by the Server.
No cleanup storage write may mask cancellation or the original failure.

The complete pending baseline settles previously open identities absent from
both successful GETs. Bad tails do not settle old identities. Stable native IDs
reuse the same notice ID/revision allocator; settled reappearance remains an
identity conflict. Bounds include old terminal/fact entries: a full 512-entry
outbox cannot guarantee arbitrary new pending admission without capacity
recovery, and never evicts open notices to make room.

At most eight bounded upsert drain batches run explicitly. Each yields and
checks the original attempt again. Partial rejection, supersession, resync need
or zero progress stops immediately, with only strictly accepted units locally
checkpointed. There is no automatic replay. Eight batches are a ceiling, not a
promise that future large typed payloads will fit. Host/storage failures are
sanitized; during reconcile, known native identity/capacity/protocol error
classes and cancellation are preserved. Constructor failures loading persisted
outbox state, including malformed/over-capacity state, uniformly return safe
projection-unavailable without exposing local storage diagnostics. A failed run
revokes its owned readiness, retaining intent for a new
native reconcile. Request counts include delivery admit/reset/upsert calls,
not native GETs or individual acknowledgement entries.

`snapshot_ready` requires a complete baseline and all current intents ACKed.
`snapshot()` additionally requires the last successful run's original registered
ticket and matching attempt/source/Host. It accepts no new ticket to legitimize
old state, and rejects closed/replaced native clients without erasing accepted
disk facts. It returns a detached authoritative pending/settled outbox snapshot;
it does not clear window/session dirty or prove history/meta/inventory readiness.
Clearing the ticket also revokes this helper's snapshot access. Long-lived RPC
snapshot authorization after whole-session clean, task/owner eviction and Server
reconnect recovery remain runtime-enablement gates; this is current-calibration
evidence only, not an enabled noticeSnapshot RPC or native end-to-end claim.

## Whole-session read calibration owner

`SessionCalibrationOwner` joins one native/AA session using one original live
ticket: meta/source/state strict ACKs, complete two-pass history including missing
message hides, and a complete reliably ACKed pending-notice snapshot. A caller
supplies three distinct locks: overall session, index-wide history, and runtime
publication. Notice uses a separate private read lock. The runtime must share the
history/publication locks across all users and separately bound admitted owners,
waiting tasks and aggregate memory. The owner starts no tasks or retries.

The call captures its owner generation before waiting for the overall lock.
Public IO-free `invalidate()` changes that generation and CAS-revokes only its
original window ticket/proof, invalidates notice readiness and releases cached
bytes. A cancelled waiter owns no attempt and cannot invalidate running work.
Runtime eviction must still invalidate, cancel and **await** its own tasks. Old
exception cleanup matches attempt identity and cannot discard replacement work.
Previously accepted disk facts are not rolled back.

History's original layout capability is captured immediately after its result,
with matching AA scope, revision and count. It is checked at pending join
boundaries, before sealing and on cache access against the same index and persistent
layout header. A newer layout cannot certify an older read. Original source,
client/endpoint/limits, open-client state and scoped Host object/five-field binding
remain fences. Checkpoint handles may be per session only with the same identity
and KV and common publication lock across prepare/send/anchor/ACK; they reload the
runtime-owned document synchronously rather than caching it across an await.
Notice's internal delivery ACKs do not carry an owner-layout guard: a layout
change can retain accepted pending facts, but the owner then rejects the join
before seal. This is not a promise of zero internal ACKs after a layout change.

`ready` means these reads/ACKs are complete, not a native cross-REST transaction,
zero event-delivery delay, runtime/inventory readiness, or write authorization.
`state_calibrated` separately reports whether the native state projection could
determine a status. A tied timestamp or unanchored outcome can retain an explicit
uncertain/disconnected state while the complete read join is ready. Partial ACKs,
incomplete history, representation gaps, incomplete notices, pending-count or
blocking-state mismatches and cache capacity return structured not-ready reasons;
there is no automatic hot retry. Known safe errors and cancellation are preserved;
unknown local/Host failures are sanitized.

Before seal, the full notice JSON snapshot must match all four scope fields and
its pending count, and be at most 1 MiB of actual UTF-8 bytes (configurable only
downwards). Scope, lease and all settled watermarks count even with no pending
notices; over-capacity is not truncated. The final freeze/check/seal/cache tail has
no await. Any failed tail revokes only this attempt's proof. Seal clears only this
session's dirty ticket, not runtime dirty, buffered events or inventory work.

`snapshot()` returns a detached JSON copy of those frozen bytes using this owner's
original registered `SessionCleanProof` and all original fences. It never passes
a fresh ticket to old data or invokes the child notice snapshot after seal has
consumed its ticket. Event/ABA, proof FIFO eviction, disconnect, source/client/Host
or layout changes revoke access. Nothing is restored across restart. The 1 MiB
limit is one frozen notice value, **not** total owner memory: the notice outbox has
its own bounded state (up to 4 MiB), and decoding has transient copies. The later
runtime admission/recovery layer must budget all of these together.

This helper is currently exercised only with synthetic native REST and offline
real Host/Server HTTP receipts; it is not wired to a Provider or noticeSnapshot
RPC, and does not establish live OpenCode end-to-end behavior.

## Bounded calibration scheduling and persistent notice budget

`CalibrationPool` owns at most four resident session owners/workers and admits
at most 32 awaiting callers, including each leader. These limits and its per-owner
256 KiB frozen snapshot budget can only be reduced. Same-session callers share
one shielded task; cancellation only removes that caller. With no callers, a
worker still completes or fails once, and its exception is observed. There is no
automatic retry, timer or waiting work queue. A fifth session when all slots are
busy fails explicitly; only an idle LRU owner's cache may be released and evicted.
`snapshot` uses existing owners only and never schedules calibration.

Idle eviction is not a native change. `release_cache` requires an idle, non-held
overall lock and no unsealed attempt; it releases only the original registered
clean proof and notice readiness. `release_session_proof` is an original-object
CAS that leaves dirty, inventory ticket, epoch and serial unchanged. This avoids
an endless dirty/recalibration cycle when the inventory exceeds four sessions.
Native revocation/reset/close still use dirty-producing invalidation. Copies,
stale/foreign proofs and already FIFO-evicted proofs cannot release a replacement.

Cancelled-but-unfinished workers retain their slots and exclusive outbox-key
ownership. IO-free `revoke` invalidates and cancels once, but cannot immediately
replace that key's owner. Done callbacks only observe errors and CAS-clear the
original entry. Each returning caller rechecks generation, entry, original scope
and, for ready, the worker's exact sealed attempt: a revoke or newer attempt
between worker completion and caller resumption cannot certify an old result.

`reset` and permanent `close` first reject admission, invalidate all owners and
cancel owned workers, then await them through one retained shielded cleanup task.
Concurrent callers reuse that task; close can upgrade an ongoing reset to a
permanent stop. Repeated cancellation of a caller cannot disown cleanup. Old
waiters remain counted until their own finally; lifecycle changes never zero
their counter. All control methods check their original event loop before any
mutation, without storage IO. The pool borrows its client and window: it neither
closes/opens them nor clears runtime/inventory dirty. Reset only resumes the
original dependencies; replacing a source/client requires closing the old pool.
An explicit first yield registers cleanup ownership before an empty drain can
complete under an eager task factory. Original shared locks and configured limits
are also fixed by identity; later owners cannot silently use replacement locks.

All pool owners explicitly receive one `BudgetedNoticeStore`, bound to the Host's
original real `JsonKeyValueStore`, identity and verified source; the Host's global
KV reference is never replaced. Under that KV object's RLock, each operation
reloads and validates the document, and each write preserves all unrelated keys.
There is no document cached across an await. Every reserved
`opencode.notices.<64 lower-case hex>` key in that file counts, across all source
generations and runtime IDs: at most 1024 keys, 4 MiB per value and 16 MiB in
aggregate. These are canonical UTF-8 **value** bytes, excluding keys/framing,
other KV data and process RSS. Replacement counts the new value once, not old
plus new. No open, settled or old-generation fact is automatically deleted.

Malformed reserved keys, non-object values, nonfinite JSON, invalid Unicode,
depth over 64 and storage IO errors fail closed with sanitized errors and fence
the source. Legitimate capacity exhaustion is explicit but does not fence source
identity or modify disk; existing over-budget data is not silently truncated.
Reconstructing a handle or confirming a new source cannot reset the aggregate
budget. Capacity discovered by a later outbox write can follow accepted
meta/history requests; those facts remain, but the session must not seal ready.
Only an error already discovered on construction/read implies no later sends.
Future explicit storage-recovery policy, live subscription/inventory wiring and
runtime registration are still separate gates.

## Whole-directory strict inventory reconciliation

`InventoryReconciler` is a caller-owned directory scan, independent of the
history index and calibration pool. It starts no tasks or retries. A matching
scoped Host, verified source and original client/endpoint/limits, KV, window,
event loop and two distinct original locks remain fixed. Busy admission fails
immediately, including an already-held shared inventory lock; rejected callers
cannot revoke the running scan. Every inventory writer for this runtime must
share that lock across the whole begin/read/complete/identity-marker sequence.
The common publication lock protects each strict send/receipt/anchor only, with
lock order inventory -> publication -> identity.

One original inventory ticket and random scan token fence the whole sequence:
strict begin ACK, all native pages from `cursor=None`, per-row meta/source ACKs,
then one complete=True strict request. No roots, archive, directory or timestamp
filter is added; archived-at-zero and child sessions remain inventory members.
No detail, active, inbox, pending or history read is made for directory rows.
No state notification or three-unit projection checkpoint is fabricated.
Every receipt is validated before accepted meta creation anchors are recorded;
a rejected source can retain that meta anchor but stops the scan immediately.

Independent limits can only decrease: 100 sessions per actual page, 1000 pages,
1024 unique sessions, native responses at most 8 MiB, and every full strict
request at most 512 KiB. The scan retains a current native page and minimal
complete entries plus bounded ID sets, not all titles, directories or history.
Complete size is accumulated from UTF-8 entry bytes and the full empty envelope,
including commas, scope and scan token; the final complete request is still
validated in full. Capacity is explicit, never truncation or several complete
requests. Both native and AA IDs must be globally unique. A short page or null
next cursor alone is insufficient: iteration must naturally exhaust and close
successfully. Bad tails, duplicate cursors/IDs and partial ACKs cannot authorize
a later complete request. Already accepted server facts/anchors are not rolled
back on failure.

After complete ACK, `record_inventory_acked` runs the original synchronous guard
inside the identity lock, checks source again, then persists without an await.
A window change while waiting for that lock cannot create a new inventory ACK
marker. Guards must return exactly None; an accidentally returned coroutine is
closed and rejected, not awaited. A previous inventoryAcked=True is a historical
source fact, never proof of this scan succeeding, and is not reset on failure.

Successful results keep their original ticket current for a later runtime join;
the reconciler retains only its latest attempt so `invalidate` can also revoke a
returned result. Failure cleanup and invalidation CAS only that original ticket
through `invalidate_inventory`, requiring runtime rebase without changing session
dirty/proofs, epoch, serial or buffered events. A stale/copied/foreign/session
ticket cannot revoke a replacement. This helper does not mark inventory/window
clean or claim that every session's history/notices were calibrated.

Strict accepted means existing Server handling/admission, not proof that a scan
token CAS matched or an atomic database inventory transaction committed. The
unique inventory writer/lock is therefore essential. An event arriving after a
complete request has been processed cannot undo already-applied remote missing
changes: local success is rejected, dirty work remains and a new scan is needed.
There is no native cross-REST transaction or zero-SSE-delay guarantee. Offline
authenticated HTTP tests cover normal/empty inventory, bad tails, real partial
storage failures, complete rejection, authentication failure and this late-event
boundary. The internal runtime wiring below uses this reconciler; default
registration and live incremental publication remain separate gates.

## Internal read-only lifecycle and recovery wiring

`OpenCodeRuntime` now selects events mode. After successful source attach with a
matching instance-scoped Host, `ReadOnlySync` owns one subscription supervisor
and one recovery coordinator, at most one inventory task and four pool workers.
Cleanup tasks are separately retained and shielded. An unscoped Host remains an
attach-only diagnostic surface, never a legacy publication fallback. Nothing is
published before the first valid `server.connected`. The normal polling scanner
skips this runtime; Server reconnect requests coalesced resynchronization.

The subscriber's synchronous callback runs after window admission/close.
Callback failures are sanitized and cannot replace a primary cancellation or
stream failure. Loop, original dependencies, endpoint and budgets are fixed;
cleanup calls only the captured original window/callback. Durable/unknown events
remain invalidation hints. Witnessed text/reasoning fragments now feed bounded
provisional previews, never canonical content, durable replay or proof of readiness.
Global events and overflow epoch changes
requeue all known state and watched full work.

State-only tasks use the same owner's session lock and distinct pool task kind.
They read detail/active/inbox/permission/form and strictly publish meta/source/
state, but do not read history, reconcile notice snapshots, seal, clear dirty or
cache RPC authority. `release_session_ticket` frees only the original active
capability, preserving dirty and inventory. Full/state workers exclude each
other; state skips busy or cache-ready owners, while full admission encountering
state reports capacity. No wrapper task is created for each event or demand.

A sealed full owner may cache a detached SessionState of at most 32 KiB encoded
UTF-8, in addition to its 256 KiB notice cache; four state caches total at most
128 KiB. No Meta cache is introduced. Both caches retain original attempt/proof,
layout and source checks. RPC cache/proof misses with unchanged scope coalesce
full work; state returns None, notices explicitly report not ready, never empty
authority. Polling a miss does not change the pending demand version or restart
an otherwise completed full calibration. Scope/storage/source errors propagate.

Successful inventory hands back only bounded immutable `(native, AA, revision)`
references (at most 1024). They replace the known mapping and prune missing state
demands. Only known inventory IDs enter the state queue; unknown event hints
require a rescan, not arbitrary detail/history or another growing hint table.
Watched/full demand is an LRU of at most 32; the four-owner pool still evicts idle
caches, so 32 watches do not imply 32 simultaneously readable snapshots. A supplied
AA/native pair must match the current source-derived identity before native I/O;
AA-only reads require a current accepted directory mapping, never a guessed ID.

The coordinator submits/reaps original tasks without awaiting long full reads.
It alternates full/state admission and rotates failures. Missing (404) demands
wait for a new event/read or directory difference; other failures use bounded
1–30 second exponential retry without jitter, with an owned timer even when no
external event arrives. Events cannot bypass cooldown. New full tasks are held
while inventory is needed/active: conservative failed-full cleanup can revoke an
inventory ticket, so continuously restarting both would starve a slow scan even
after native changes stop. State-only tasks do not revoke inventory. Each of the
at most four existing full workers can revoke at most one more scan; none can
restart until a subsequent scan completes, preventing unbounded local starvation.
Inventory capacity/authentication/source failure therefore also keeps full work
pending, not a license to bypass directory readiness.

Native reconnection checks the original endpoint/PID/raw attached version and up to eight
accepted creation anchors. Imported sources need at least one surviving match
and no conflict. Transient errors retry, never certify an empty source. Process,
version or anchor conflicts and historical empty-anchor ambiguity quarantine the
bundle and drain its tasks. Re-discovery, credential rotation or a different
process needs explicit stop/attach and the existing continuity decision flow.
An old bundle can fence only its own original source, never a later calibration.

Stop fences identity first, drains all owned workers/subscription, then closes
the client. Repeated/cancelled callers cannot disown cleanup. Foreign-loop calls
fail before mutation; original-only cleanup cannot close substituted foreign
dependencies. Eager-task entry barriers register worker/cleanup ownership before
external callbacks; full result consumers reject an already registered successor
even if that successor has not yet reached its first native read.

## Source-evidenced ephemeral invalidation lanes

Fixed v2.2.5 `event.ts`, `session-event.ts`, `bus.ts:465–484`, the session
projector/updater/store and publisher distinguish live-only fragments from REST
projection changes. Only `session.text.delta`, `session.reasoning.delta`,
`session.tool.input.delta` and `session.tool.progress` receive a narrow exemption.
They do not run the native database projector. The fixed built-in generic
listeners either allowlist unrelated event types or require SessionEvent.Durable;
no built-in typed consumer of these four was found that mutates the calibrated
detail/active/inbox/permission/form views. This evidence concerns the pinned
built-in native paths, not arbitrary plugins: plugin wildcard subscriptions can
invoke write APIs. Their subsequent durable/unknown events remain conservative
invalidations; native REST atomicity or zero-event-delay is not promised. Some
calibrated activity/pending views are process-local, not database-persistent.

The window classifies only a bounded, strict, detached JSON decode, before
revoking capabilities. Required envelope fields are id (`evt_`), finite created,
type and data. Optional metadata must be an object; optional location has a string
directory and optional workspaceID (`wrk`), not null. Data requires the verified
session hint, assistantMessageID (`msg_`), and exactly the native type's ordinal/
delta or tool id/delta or tool id/metadata fields. Ordinals are nonnegative
Python integers within the finite native-number range; strings and nested JSON
remain subject to the existing strict Unicode/depth/byte bounds. Native tool ids
and deltas may be empty strings. Unknown extra fields or any present durable key,
including null, take the conservative lane. This is AA's deliberately narrow
allowlist, not a claim that upstream Schema.Struct rejects every extra field.
Session hints retain the bounded client's existing route-ID restrictions.

`admit` returns the actual immutable BufferedEvent (with a window-derived lane),
or None on overflow. The original append boolean interface remains compatible;
callers cannot supply an ephemeral flag. A verified event/hint mismatch causes
global invalidation. Only successful same-epoch ephemeral admissions notify
`ephemeral`; overflow or epoch changes use the old global recovery path. Queue
count, single-event bytes and aggregate bytes have exactly the existing limits.
No consumer still means bounded retention and conservative overflow, not an
unbounded log.

After original scope/source/loop checks, ReadOnlySync consumes same-epoch
ephemeral bytes before modifying demand versions, inventory dirty, reset state or
pending queues. It does not wake recovery, request full/state, create a task or
start a timer. All other events retain their prior fences. A calibrated full
proof authorizes the REST projection and activity/pending views, NOT live bytes
that have not been projected by native durable boundaries. No temporary text,
tool id map, message map or terminal metadata is accumulated here.

The native publisher keeps fragments in memory and Text/Reasoning.Ended supplies
the full replacement value; tool terminal content/metadata is self-contained.
The normal pinned tool-input publisher does not emit tool.input.delta, despite
its public schema; synthetic tests do not prove actual emission. Only per-source
ordering is evidenced, not global ordering across publishing fibers. Durable
sequence gaps are possible and are not a transport-completeness proof.

Offline tests exercise all four complete shapes through SSE/admit/notify, the
existing pinned text-delta fixture, malformed/durable disguises, overflow/source
fences, and real runtime slow inventory/state/full completion while fragments
continue. Long-stream tests preserve sealed cache attempts without extra native
reads/ACKs or retained payloads; a durable end still withdraws that session's
authority and recovers, without revoking another session's sealed proof.

## Bounded provisional candidates (not wired to the runtime)

`LiveCandidateStore` is a pure, synchronous store for caller-supplied ordered,
exactly-once step/part start, text/reasoning delta and end facts. It does not parse
SSE, authorize fresh native messages, verify source/epoch/layout, allocate slots,
read REST/KV, publish or spawn tasks. Its original-object step handle fences only
this store's current entry; it is not a clean proof or publication capability.
Snapshots are immutable `StepCandidate`/`PartCandidate` values, always explicitly
provisional, never `MessageProjection`/`RuntimeTimelineItem`. Their tuple order
is not a timeline order. An ended candidate is still not durable authority.

Starts require contiguous zero-based ordinals separately for text and reasoning.
No start, repeated start/end, skipped ordinal, post-end delta, malformed body or
overflow retires the entire target handle and frees its retained bodies. Ends
replace the whole value, including shorter, non-prefix or empty strings. Empty
deltas create neither chunks nor versions; an empty/unchanged end still changes
the key's state/version. A repeated step start retires the old entry and refuses
automatic replacement; a subsequent explicit admission needs the caller's own
revalidation. A stale/copied/foreign handle cannot change or release a successor.

Hard ceilings: four sessions, one step per session, 64 keys per step, 4096 chunks
and 64 KiB UTF-8 body per key, 8192 chunks/256 KiB per session, 32768 chunks/1 MiB
globally. A nonempty end replaces its prior chunks with one; an empty end retains
none. These are body/object-count budgets, not a claimed RSS ceiling. A fifth
session is refused without evicting existing entries. There are no unbounded
invalid-ID, tombstone, snapshot, in-flight or ACK registries. Snapshots belong to
consumers, which must separately bound their retention. Explicit release/reset
fences old handles; no suffix can revive a retired handle.

Pinned runner evidence (`runner/llm.ts`, `runner/step.ts`, publisher) narrows the
ordinal issue: normal retries reuse an assistant ID only before outputStarted,
all part-creation paths set that flag before awaiting publication, and a
continuation after output gets a fresh ID. Under a separately proven normal
fresh/empty-retry admission, native ordinal n can identify the n-th part of its
type. This does not hold for arbitrary repeated starts/imports/API/plugin
rewrites, and does not establish content freshness. REST may already contain an
end while SSE is still delivering earlier deltas, and a text end can legally be
empty. Neither prefix comparison nor an observed start proves a live body newer
than REST. Explicit provisional previews need their own reviewed protocol and
must not alter the canonical body. Overwriting/appending to canonical history
still requires a common watermark or equivalent relative-freshness proof;
approving a preview protocol is not that proof. A missing start/retired handle
cannot be revived by an end; future wiring must revalidate and readmit it.

The native SSE feed explicitly fails subscribers on its dropping-queue overflow
or serialization failure; it does not silently continue after those losses.
There is no cross-connection replay or shared REST/SSE watermark. Future wiring
must clear candidate generations on disconnect/overflow, source/owner eviction,
rewrite or ambiguous binding, with an explicit narrow policy for durable facts.
It must independently verify fresh admission against a complete baseline, use
the same original subscription, retain bounded ACKed templates, require sealed
owner/layout authority for direct publishing and use existing-only ledger writes.
Full and live publishing need one lock-time join and captured-version ACKs, not
per-delta tasks or latest-version equality that starves slow ACKs. None of this
wiring is delivered by the pure store. Native probes remain a separate gate.

## Existing-only part preparation (not a live publisher)

`PartLedger.prepare_existing_message` constrains the local part transaction. It
accepts only the existing `MessageProjection` shape with `complete is False` and
the stable root first. It does not accept `StepCandidate`, infer an ordinal's
history identity, prove freshness, read native state, check sealed owner/layout
authority or publish/ACK anything. The original full/partial `prepare_message`
semantics are unchanged, including slot growth, removal and restoration.

Before allocating a revision, the same index transaction resolves every input
ID under its source/session/native message, requires it already exist and checks
its exact saved order_seq (`message base + part slot`) and increasing order. The
root's canonical digest (excluding only revision) and its saved hidden flag must
both remain unchanged: a normal hidden assistant root stays hidden, a visible error
or gap cannot be hidden/replaced. Every other included part must be non-hidden
both in saved facts and input. Including an unknown/hidden non-root part, an
unknown message, a changed/omitted root, wrong scope/order, duplicates or complete
snapshots is refused. Other existing parts may be omitted and stay completely
unchanged; no new slots, revival, tombstones or order normalization are allowed.

Successful preparation stores newer local revisions/digests only for included
existing items. Omitted rows, receipts, layouts and presence remain untouched;
the result has `representation_complete=False` and zero tombstones. Semantic
rejection does not advance the header/floor or mutate any table. Storage faults
retain the existing rollback/sanitization/source-fence behavior. These are local
slot invariants, not publication/cache authority. The read-only live publisher
uses the same existing-only transaction with original sealed owner/source/layout/
step guards, bounded REST-confirmed ACKed templates, one publication lock,
separate content/preview semantics and strict receipts.

## Provisional preview marker codec and read-only publication

`live_preview.py` operates on canonical `RuntimeTimelineItem` text/reasoning
parts only. It is not a native projection converter, publisher, freshness or
source proof, ACK, generation gate or timer. Root/tool, hidden and partial
items are refused. The pure converter remains unchanged. The existing-only
publisher attaches validated markers only to running text/reasoning with empty
canonical text, under original owner guards and strict receipts. Default
registration is read-only; instance readiness remains a live runtime condition.

The separately labelled preview is a full provisional prefix under
`content.opencodeProjection.livePreview`:

```json
{"version":1,"provisional":true,"previewId":"opaque_Gen-1","keyVersion":1,"text":"prefix"}
```

Exactly these fields are allowed. Version is exactly integer 1, provisional
exactly true; previewId is 1–128 ASCII letters/digits/underscores/hyphens;
keyVersion is an exact positive integer up to JS safe integer (no booleans or
float coercion). Text may be empty and must be strict UTF-8, at most 64 KiB.
`LivePreview` is immutable and omits text from its repr; malformed data produces
sanitized errors without retaining exception chains or bodies. Wire dictionaries
and the shared `RuntimeTimelineItem` still contain bodies and must not be logged.

Attach/replace/strip deep-detach the item and change only the marker and its
contentHash. Canonical text, other content/flags, status/type/role, source,
order, metadata and the caller-supplied revision remain unchanged. Actual
durable publication requires a new ledger-allocated revision; this codec
does not authorize sending with the old one. Removing an attached marker
restores the normalized baseline and original hash. Replacing a marker is not
an ordering/freshness check: the caller still owns generation/version policy.
Malformed items/markers are refused, not silently repaired. Combined content
must fit the final JSON-escaped 96 KiB budget and the whole item 128 KiB;
overflow returns the complete detached, unmarked baseline, never a truncated
prefix or old marker. Invalid/oversized marker bodies are protocol errors.
The codec owns no retained cache, tasks or I/O; message 2 MiB and strict batch
budgets remain additional caller obligations.

The implemented transport is restricted option A: markers use existing
durable timeline writes, **not** an in-memory-only/ephemeral channel. They affect
hashes, ledger digests/revisions, Server changed/updatedSeq and activity/read
side effects. Prefixes can remain in the database/backups after display expiry;
expiry is not erasure. The marker must never replace canonical text or be used
as canonical copy/search/export/title/status data. It does not establish that
SSE content is newer than REST. These side effects occur on actual publication,
not inside the pure codec. Public shares strip markers on storage and read.

All three clients now have actual activation/expiry wiring and minimal display.
Their contract (offline verified, not device acceptance) is:

- Only strict new events on the current WS connection after
  `session.subscribed` can activate. Event sequence equals item.updatedSeq and
  exceeds both subscription highwater and the item's **pre-event** seen seq;
  canonical merge and preview consideration occur in one reducer action.
  REST/disk/cold-start/recovery/reconnect snapshots never activate; stale REST
  must not lower seen seq or revive markers.
- Local monotonic display lifetime is at most 30 seconds from first reception
  of the new version, not a guarantee about native content age. Same-version
  duplicates/revision bumps cannot renew it; genuinely higher keyVersion may
  start a new display lifetime after simple TTL expiry.
- Seen state is bounded by 64 `(partId, previewId)` keys, storing maxVersion,
  retired state and required sequence only, not body/per-version history.
  Full without marker, generation switch, source/owner/ended retirement makes
  that previewId permanently retired within the physical WS connection, including higher
  versions (A→B→late A cannot revive). TTL expiry alone does not retire an ID.
- Disconnect, foreground resume and scope switch clear display immediately.
  A new connection requires fresh subscription/highwaters. Seen overflow clears
  all previews and disables them for the physical connection. Reset requires a
  new physical WS object followed by its own `session.subscribed`; a second
  subscribed message on the same WS never clears seen state or re-enables it.
  Foreground resume/scope switch likewise need a new physical connection to
  readmit previews. Old connection callbacks cannot mutate its successor.

Server same-content revision bumps do not refresh time/seq, and its broker can
drop old events when a subscriber queue fills. Consequently `updatedAt` plus
client wall time and delivery of a clear marker are not reliable expiry gates.
Full/live still need one publication lock, current ACKed baseline templates,
sealed source/owner/layout/step guards, only-existing slots and bounded strict
ACK handling. No canonical body overwrite is authorized by this design.

## Three-client pure preview lifecycle gates (standalone contract)

`desktop-workbench/renderer/src/components/session/opencode-live-preview.ts`
and `web-next/src/components/session/opencode-live-preview.ts` implement the
same in-memory **pure gate**, not the WS/reducer/timer/UI integration. Both
applications keep local production modules; an offline parity test compares
their helpers and 93-case contracts after line-ending normalization, without
cross-application production imports. Android's
`feature/sessiondetail/OpenCodeLivePreviewGate.kt` implements the equivalent
pure lifecycle contract in Kotlin; it is not a WS/reducer/Compose integration.
These standalone units do not deliver rendered UI. Windows and Web owner/effect/
UI wiring is described below with offline evidence; Android actual integration,
real browser/native acceptance and marker publication remain gated. Standalone
JVM tests are not an Android APK/device result.

One gate is permanently bound to the original physical connection object and
copied session/runtime/source-generation scope. Foreign connection methods
return before touching clock or state. It has no reset/rebind; close and any
budget/clock failure release its bodies and permanently disable the gate.
Only the first subscribe sets the highwater. Each integrated WS owner must enforce
exactly one gate per physical WS; constructing a pure gate is not proof of a
network subscription. Repeated subscribed frames cannot reset state.

`observeLive` is reserved for actual current-WS item-created/updated frames,
not REST/replay/recovery. It requires event sequence equal to item.updatedSeq
and strictly above subscription, **pre-event** item sequence and a bounded
gate-global live highwater. Cross-part out-of-order frames are conservatively
ignored; this is not a claim of out-of-order liveness. Actual integration must
call the gate and merge canonical state within one reducer action. Shape checks
validate preview fields/scope/type, not crypto hashes or native freshness.

Each integrated WS callback must capture monotonic receivedAt when receiving the
frame, retain it through buffering, and separately pass processing now. Only
processing now must never regress; an earlier buffered receivedAt is valid.
Both clocks are finite/nonnegative and safely support adding 30000. A version
expires when `receivedAt + 30000 <= now`. Even already-expired new versions
advance seen/sequence and generation retirement without retaining text, so
re-delivery cannot give them a new lifetime.

`observeSnapshot` never activates; it remembers accepted marker versions and
sequences so a later higher-revision/same-version frame cannot activate a cold
prefix. Higher snapshot versions/IDs remove old display without copying text
into active state. Same-version observations do not renew display. Unmarked,
partial, hidden or malformed accepted observations retire that part's already
seen IDs; stale snapshots/retire calls are ignored. Explicit `retirePart`
requires a throughSequence at least the part's seen sequence and advances only
existing seen records; an ordinary status done is not an ended/freshness proof.

Seen state has at most 64 `(partId, previewId)` keys, with maxVersion, retired
and sequence but no body/history. Active state has at most one overlay per
part, at most 64 overlays, each at most 64 KiB strict UTF-8, 256 KiB body bytes
in total. JSON wire/message budgets are separate. JS isolated surrogates are
rejected, not silently replaced by TextEncoder. Replacement subtracts old bytes
and sweep runs before admission; overflow disables the whole gate, not eviction
or truncation. Unmarked unseen parts never create tombstone/sequence entries.
Snapshot outputs detach/freeze metadata; consumer retention needs separate bounds.

The helper has no I/O, timers or persistent storage. Snapshot/nextExpiry reads
sweep expired bodies; the integrated lifecycle must own one expiry timer and close on
disconnect/background-resume/scope change. This helper alone does not deliver
those lifecycle integrations, rendered labels, canonical copy/search/export
separation, cross-client conformance or any authorization to publish markers.

The Android pure gate consumes raw `JSONObject` values, not reconstructed
timeline DTOs. It uses referential connection identity (`===`), immutable copied
scope/overlay values and an unmodifiable detached output list. All calls must be
serialized by the future owner. JSON string/boolean/null coercion is forbidden;
safe nonnegative integer sequences/key versions use Long up to 2^53-1, while
finite monotonic millisecond clocks use Double to preserve fractional times.
Decimal exponents are magnitude-checked before exact-integer conversion, without
expanding enormous integers. Strict UTF-16/UTF-8 checks match the TS body bounds.
Invalid scope strings are not retained, and overlay toString redacts the body;
raw JSON and explicit text access still contain bodies and must not be logged.
The original Int timeline DTO narrowing was not fixed by this pure helper;
the later numeric-ingress phase below migrates that timeline chain to Long.
Actual preview wiring must still preserve raw sequence/highwater evidence and
receipt timestamps through canonical merging and buffering. Android SDK/Gradle
and on-device validation, plus actual owner/timer/UI acceptance, remain gates.
The offline TS/Kotlin differential traces cover the canonical integer contract.
Noncanonical fractional JSON tokens can be rounded to integers by JS parsing
while the JVM test JSON library preserves a BigDecimal and conservatively
rejects them. This is not a guarantee about Android platform JSON parsing and
does not authorize relaxing the integer schema.

### Windows canonical state owner prerequisite (not preview wiring)

Windows `SessionDetail` now uses a component-local `session-remote-store.ts`
through `useSessionRemoteState`. Only its remote/canonical state moved; other
UI state, business merging and APIs are unchanged. Unlike React useState,
business updaters synchronously execute once outside rendering, and external
store writes are not promised to be nonblocking transitions. getSnapshot only
returns the cached reference, with no gate/clock reads. Callers must keep values
immutable. Calculation failure preserves the stored reference, not arbitrary
external callback side effects. Listener writes commit synchronously with bounded
nonrecursive notification (64 rounds); notification faults are aggregated only
after other subscribers run and cannot roll back a committed value.

The hook changes owner on sessionKey, preserving same-key method identity;
old setters cannot mutate a successor. Approval-removal and scroll-pruning
callbacks depend on the current setter to avoid retaining the initial owner.
StrictMode resubscription does not permanently close the store. This prerequisite
alone established only the canonical commit point. The later Windows marker,
receipt, owner and rendered overlay integration is described below. Gate
integration must finish fallible canonical calculation before
advancing mutable gate state, fail-close after a gate failure, and publish a new
cached snapshot even for overlay-only expiry/retirement.

### Windows canonical marker separation (not live display)

The Windows timeline merge now strips the reserved
`content.opencodeProjection.livePreview` path from both current and incoming
items, including initial snapshots, live upserts, recovery snapshots, older
pages, optimistic preservation and review history. This is copy-on-write:
unaffected items keep their references, confirmed text/source are unchanged,
and no full-history deep copy is introduced. A malformed non-record projection
namespace is dropped; a record retains all fields except livePreview, regardless
of marker validity. This is sanitation, not marker validation or source trust.

Server `contentHash`, revision and updatedSeq remain wire-version facts. The
retained hash is NOT a digest of the sanitized content. A sanitized item must
not be resubmitted as original wire data or used as an integrity proof.
Original API/WS objects remain untouched: the integrated owner must use their
version/sequence evidence during the same atomic canonical/gate commit, before
discarding their preview bodies. There is deliberately no global API sanitation
that would remove that evidence before the gate can observe it.

TimelineEntry also sanitizes raw callers before message/system/unknown JSON
rendering and the context menu. Remote export sanitizes each page before
accumulating items; the shared download function sanitizes both memory and
remote exports again. The production memory callback feeds canonical items into
the review/sidebar store; the store itself remains a generic direct-write API.
These guarantees cover canonical/memory/review state and local item exports,
not every raw response/event buffer or arbitrary user text containing the same
strings. They do not erase durable Server markers/backups. Server share storage
and public JSON still need their own sanitizer before any marker publication.

The Windows WS owner locks generation once from a strictly valid,
canonical-accepted item matching session/runtime, never from an assumed
SessionView.metadata field (it is not exposed). Conflicts close the physical
connection's preview admission, not rebind it. The latest-100 cold read is not a
complete seen inventory: each unknown (partId, previewId) pair's first marker must be treated as a
cold version even if delivered live, and only a later higher keyVersion may
display. Lifecycle observations must preserve intermediate unmarked/changed-ID
upserts before coalescing: otherwise A→unmarked→A and A→B→late-A can revive a
retired preview. Windows now wires the actual owner/gate, local timestamp
provenance, expiry timer and DOM visibility/blur/focus fences. Rendered temporary
labels are now implemented for Windows and Web with separate offline component tests;
real browser/native end-to-end acceptance, Android actual integration,
three-client and Server-share gates remain closed.

These unknown-part and ordered-observation rules are additional requirements
for the integrated owner, not the pure gate's default admission policy. The
Windows/Web pure gate has an optional coldStart argument used by both clients'
owner; its own bounded seen table consumes first versions and live watermarks
without activating them. Android still needs an equivalent integrated path.

## Remaining integration requirements

Windows receipt wiring has passed offline effect tests and independent review,
separately from the pure gate and from live display. ReceivedSessionEvent is a local envelope extension: real
onmessage attaches the original physical connection object and performance.now
captured before parsing, while REST recovery attaches kind=recovery without a
fabricated live clock/connection. Queues, drains and capability filtering retain
these objects, never relabeling old frames with a new socket. Receipt is not an
item field, network protocol extension, canonical export field or freshness proof.

OpenCode upserts (recognized by session/item identity, source or the reserved
namespace, including unmarked/malformed facts) are now coalesce barriers. The
30Hz batch window remains; ordinary runtime coalescing and the existing stable
sequence sort during recovery drain are unchanged. This preserves lifecycle
facts, not a guarantee of end-to-end receive ordering. Windows gate integration
distinguishes receipt time from monotonic processing now. This receipt stage does
not add a global byte/event bound to the existing raw HTTP/WS queues.

Windows owns one preview gate per physical socket, locking scope only from a
strict valid raw marker accepted by the canonical merge. HTTP requests capture
their physical attempt at request start; late old responses may merge canonical
data but cannot seed a successor gate. REST receipt remains kind=recovery; a
local WeakMap tracks attempt ownership without adding wire/item fields. Initial
snapshot loads retain rawItems only transiently beside sanitized canonical data.

Each batch completes all pure merges and accepted-observation preparation before
advancing the gate and publishing canonical items plus a separate cached local
openCodePreview field in one serial-store update. Equal-sequence older losers
cannot retire a preview. Actual snapshot removals conservatively retire tracked
IDs at an allowed watermark; absence is not native deletion proof or a new
tombstone. Postcommit listener failure does not replay versions or renew TTL.
One owned timer publishes expiry-only snapshots; close/cleanup/background cancels
it, and returning to foreground replaces only OpenCode sockets. Cached render/
getSnapshot reads do not sweep clocks/gates. Local memory/review/export projections
omit the overlay field. This owner/effect evidence is offline validation, not
rendered UI or real browser/native end-to-end validation. Separate Windows
component evidence follows below.

### Windows rendered temporary preview (offline component validation)

SessionDetail scopes a preview context to its timeline group map. Single rows
and expanded reasoning/tool groups use OpenCodeTimelineEntry, which renders the
ordinary TimelineEntry unchanged, then a sibling temporary preview section
outside the canonical card/copy menu. Selection checks canonical item/session,
runtime ID/type, source generation and assistant text/reasoning shape; hidden,
partial, missing, mismatched and readOnly items do not display. Shared callers
without the local provider also do not display. Existing groups are not forced
open. Render reads cached values only, without gate/clock/timer calls.

The translated Marker labels the surface as temporary and unconfirmed. Its
bounded-height pre renders React plain text, not HTML/Markdown, links or actions.
Item-copy/export data stays canonical; users can still deliberately select and
copy visible temporary text, including via page-wide selection. This is not an
assertion that the clipboard can never contain a preview. Tests execute the real
component/context, React/Marker, selector and canonical dispatcher/sanitizer with
heavy downstream Card/Menu primitives stubbed. Existing canonical-copy/export
tests are separate evidence. No real app/browser/native E2E, model or marker
publication is authorized or claimed by these component tests.

### Web actual integration (offline validation)

Web now has local copies of the serial store/hook, canonical sanitizer, preview
owner and rendered view, wired through its real SessionDetail. The reviewed
Windows receipt/physical-attempt, cold-start, atomic publication, expiry and
DOM foreground contracts above apply to Web as well. Nine shared production
modules have source-parity assertions; event-state parity excludes only Web's
pre-existing capability-record canonicalization optimization, which retains
its own duplicate-record/read-count regression. Web session-view keeps its own
host/toolbar/floating-panel layout; only per-page export and final download
sanitation are added there. Locale dictionaries receive only the new label.

Tests execute Web-local production declarations/components and mocked network
effects, not Desktop production imports. This does not establish a real Next
production build, browser/share-page E2E or native/three-client acceptance.
Server-share sanitation, Android integration, raw queue budgets and Connector
publication remain separate implementation gates. Next production build and
real three-client/browser/native acceptance are still validation gates, not
claims that Windows/Web remain unwired. Live P0b/D4 probes also require separate
authorization. No marker or runtime is enabled.

### Android canonical projection (offline validation, owner still unwired)

Android now sanitizes reserved markers before converting any timeline item to
visible messages or rawContent JSON. It uses copy-on-write content/flag paths,
without mutating the raw transport item or changing server version/hash facts.
Existing projected rawContent gets minimal reserved-namespace sanitation at
public merge/sort boundaries; ordinary text is not globally censored, and
already-canonical flag JSON is not reparsed on every batch.

Known OpenCode ordering entries retain identity, revision, updatedSeq, hidden
state and an explicit zero-visible-row fact (emptyProjection). The zero-row
fact is recorded even before OpenCode identity is known, but only OpenCode
uses it as a row filter. A hidden flag is accepted only
with strict version/generation/boolean fields and partial=false. Either side's OpenCode identity
selects updatedSeq-first arbitration; ordinary runtimes retain their existing
revision-or-sequence policy. Older-page equal sequences keep current ordering
and card bodies; normal live ties prefer incoming. Both message groups are
filtered to the selected exact revision/updatedSeq and zero-row result before empty-group branches,
so hidden then empty-visible cannot be filled by an older row. A latest-N
snapshot neither deletes known OpenCode versions/rows by omission nor creates
tombstones for unknown absent IDs. Native hiding needs an explicit same-ID
update. This is canonical inventory, not a preview seen registry or a new
full-history memory bound.

The canonical phase's base tests compile real DTO/state/projection helpers on
the JVM, without the full controller/reducer/Compose. Its independent expanded
review also executes the real reducer. Neither subset executes platform
org.json or an APK. The later numeric phase below executes more of the real
controller chain, and the receipt phase below preserves raw provenance and local
receive context. The kernel stage alone is not screen serial ownership; the
later lifecycle section below describes actual Screen/Controller/timer wiring.
Partial labels and Compose preview display remain pending. There is no local full-JSON export in this
Android path; Server-created sharing/public JSON still needs Server sanitation.
No APK/device acceptance or marker publication is established here.

### Android timeline numeric ingress and recovery barrier (offline)

Timeline item orderSeq/revision/updatedSeq, page/snapshot/state nextSeq, projected
ordering/messages, and history/changes parameters now use Long end to end.
The reducer no longer clamps event cursors to Int.MAX_VALUE. Non-timeline
session/runtime/notice metadata still has Int fields; no all-Android migration
is claimed, and these fields must not supply future gate freshness evidence.

Real REST/snapshot/event decoders validate original JSONObject numeric values
before DTO conversion, using the same bounded exact-integer helper as the gate.
Absent legacy fields keep their documented 0/1 defaults; present invalid values
fail, rather than coercing strings/null/fractions or silently defaulting to 0.
This does not preserve original wire number lexemes or replace JSONTokener;
the existing platform/JS fractional-rounding limitation above still applies.
Synthetic fallback/optimistic ordering can exceed MAX_SAFE locally in Long;
it is not wire evidence or permission to exceed the gate's safe-integer bound.

Event cursors require canonical ASCII seq:(0|[1-9][0-9]*) within MAX_SAFE and
must match the envelope sequence. A present subscription payload cursor must
match too. Snapshot cursor and nextSeq must agree when both are present;
legacy absent-field defaults remain explicit. Recovery nextCursor cannot be
below the request cursor or this page's events, but may legally be higher,
including on an empty page. A bad recovery response is rejected atomically.

The session realtime parser only returns null for keepalive; malformed frames
throw a fixed, body-free error and trigger reconnect. Live batch delivery waits
for pending recovery, including recovery started by a subscription in that batch.
Failed recovery closes the incoming channel and enters reconnect without
delivering that response or queued live batch. An independently cancelled child
is not success merely because Job.join returned; parent cancellation still
propagates. Persistently corrupt history may keep failing; no cursor reset,
skip, self-healing guarantee or new raw-queue memory bound is introduced.

Offline tests compile the real API, controller, reducer and realtime production
closure with cached library jars, not cached old DTO classes or API/enum stubs.
In-memory HTTP/WS fixtures execute real parsers and the realtime controller;
they do not open sockets or validate actual Android lifecycle/Compose behavior.
SDK/Gradle/APK, platform org.json, serial physical-WS ownership, temporary UI,
Server share sanitation and Connector publication remain separate gates.

### Android borrowed wire evidence and local receive receipts (offline)

Real item/event JSON decoders now attach optional short-lived evidence containing
the original JSONObject reference. Item evidence points only at the item, not
back at its entire envelope/page. Raw content/source children remain shared:
this is borrowed mutable JSON, not an immutable identity/freshness proof. A DTO
copy can retain stale evidence. The serial owner must revalidate raw
identity, tuple/scope and the actual canonical winner in one transaction.

Evidence and receipts are ordinary public classes needed by public DTO types,
with internal constructors/fields and fixed redacted toString. They have no
generated data-class components. Projection clears evidence even when there is
no marker, so canonical DTOs, ordering and messages do not carry it. Raw input,
source and server hash/version facts are not mutated. This does not make the
enclosing DTO's existing text/content fields log-safe.

The session-only WebSocket listener samples a local monotonic clock exactly once
at onMessage entry, before queuing. The receipt contains origin=Live, the
referential token of that physical connection and that original receivedAt.
Parsing/queuing/batching/copying does not resample it or accept wire-reported
receipt fields. Each HTTP recovery page gets a fresh local attempt token taken
before the request, origin=Recovery, the current physical-connection token and
no receivedAt. REST/snapshot items have
raw evidence but no receipt yet. DTO-only transports never acquire fabricated
raw evidence. The dashboard listener is unchanged.

The default receive clock shares one System.nanoTime-relative origin in
milliseconds, also available to the future screen owner; it is not Android
elapsedRealtime, a wall clock, or device sleep/background TTL acceptance.
Invalid injected clock values are preserved for fail-closed validation, not
repaired. Receipt tokens do not reference sockets or controllers. The original
public retryDelay constructor forms, including trailing lambda, remain valid;
the explicit five-argument clock injection seam is internal.

Thirty-Hz transport batches preserve every original event, receipt and order,
including A-to-unmarked-to-A. This is not yet a per-event canonical/gate
transaction and proves no gate retirement lifecycle. Unconsumed queues/last
batches can retain raw JSON; there is no prompt-GC or bounded-memory claim.
The unbounded raw queue budget remains a release blocker. The serial kernel
below is separate from actual screen ownership. REST-attempt/canonical
association, foreground/disconnect fencing, owned expiry and Compose preview
are still pending. No marker or provider is enabled.

### Android preview transaction kernel (offline kernel stage, plan 13.61)

OpenCodePreviewOwner is a synchronous, caller-serialized kernel for one physical
connection. It has no listener/timer, socket, raw history or second seen table.
Its reads return cached view/nextExpiry without consulting time. The caller must
publish its single canonical-plus-view result atomically, on the
screen's serial owner. The kernel stage alone did not connect Screen/Controller;
the actual wiring is documented below. Ordinary runtime batch semantics remain.

applyEvents first executes the real reducer for each original event and prepares
short-lived accepted-winner observations. Only after the entire pure batch
succeeds can any clock/scope/subscription/close or gate state change. A pure
failure leaves the gate/view untouched; gate failure closes only the preview
while returning the successfully computed canonical result. Each step retains
only session and winner references, not a full intermediate timeline. Hidden
and zero-row entries still have ordering inventory. Snapshot duplicate selection
uses the highest updatedSeq, with the last input winning equal updatedSeq; a latest-N omission does
not delete known OpenCode inventory or synthesize unknown-part tombstones.

Envelope protocol/id/type/session/sequence/cursor must match the borrowed raw.
Upsert event and item sequences must agree, and the item must belong to the
owner session. The actual item decoder rechecks all scalar/derived DTO fields
and content/source reference identity against raw; this is not a deep immutable
or receipt-time proof. Upserts require the exact raw payload.item reference.
Snapshots require full array length, order, every index's raw-object identity
and complete DTO consistency, including when a copied DTO dropped all items or
changed a nonwinner's tuple. An accepted upsert with no candidate still needs
raw-payload/DTO consistency checks; copying payload.item to null cannot bypass
a clear. Valid losers then return without touching the clock or gate.
Validating just one winning item is insufficient. The selected canonical revision/updatedSeq and per-step winner
must match before observation. Missing/inconsistent evidence on an accepted
relevant update closes the owner, without rolling back canonical.

Only a local Live subscription receipt binds the first subscribe highwater.
Recovery requires the current physical token and a nonnull per-request attempt;
it is always cold. Foreign relevant winners close preview without advancing its
clock/TTL/seen state; foreign losers/duplicates/unrelated updates do not touch
the gate. Any accepted step leaving the session/runtime scope closes the owner.
Generation binds only through a strict accepted raw marker that passes a
temporary gate's cold validation; it cannot be reset on the same connection.

The owner also retains a scalar floor for selected OpenCode-related live
upserts before generation is known. A selected unmarked OpenCode upsert consumes
that floor, not just marker candidates; unrelated ordinary items and valid
losers do not touch the gate, clock or floor.
Freshness is checked against the old floor before consuming the new sequence;
this is not an all-event watermark or another seen table. A current winner
that cannot pass strict live freshness may update an already-bound gate only
cold, clearing stale overlays without granting TTL, but cannot newly bind scope.
Integrated live observation uses coldStart=true: each unknown pair first seeds
cold, while admissible live sequences still consume the gate's global floor.
The optional pure-gate argument defaults false, preserving existing callers.

Expiry uses original onMessage receivedAt and an independent processing now;
bad/backward clocks, scope conflicts and budgets permanently close the owner.
Sweep is explicit, not a render/read side effect. The kernel stage alone
established no owned timer, REST attempt association or lifecycle fences;
their actual wiring is described below. Neither stage establishes Compose
preview display, SDK/APK or device acceptance.

### Android actual lifecycle and REST wiring (offline, plan 13.62)

SessionDetailScreen serializes SessionPreviewLifecycle calls on Main.immediate.
The page has a referential identity and visible epoch, independent of sessionId
string equality (including A→B→A). Each physical connection has a new Any token
and monotonically increasing controller generation. The internal distinct
startWithPhysicalConnection entry awaits started on Main before requesting a
ticket/opening the socket. The original public start signature is preserved.
Native failure/close dispatches terminated via a page-owned scope, independent
of the realtime/recovery child. Duplicate/old termination cannot close a newer
owner; stopped/disposed pages invalidate synchronously and cannot reopen one on
the same token. Unknown/ordinary runtimes retain original batch semantics.

Initial/refetch and older REST calls return a short-lived canonical observation
plus original borrowed item DTOs. Their IO builder and Main compute APIs do not
mutate optimisticStore. Screen captures page/epoch/physical attempt before the
request, including null when no socket exists; response handling never relabels
an old request with a new owner. Old page/background-epoch results, errors and
UI side effects are discarded. Request slots use identity CAS: old finally
cannot release a new epoch's request; stop/dispose clears loading and slots.

For the same page, old/no-socket responses may still merge canonical under the
real reducer. A selected related OpenCode winner or scope change closes the
current preview without advancing its clock/seen/TTL. Legitimate losers and
unrelated changes do not touch it. Matching current attempts can only observe
cold, after actual canonical computation and full raw/DTO revalidation. The
initialized snapshot merge and older merge keep current on equal updatedSeq;
the uninitialized snapshot short circuit really chooses incoming, even when
older. Such a canonical sequence rollback closes preview instead of leaving a
newer overlay or lowering its floor. Duplicate IDs use highest updatedSeq/last
equal input; latest-N omission is still not deletion evidence.

Screen's Snapshot.withMutableSnapshot blocks only assign precomputed canonical
state and cached frame. Successful publication precedes optimisticStore
reconciliation, scrolling and notifications. A publish exception closes preview
and retries only the computed assignments, never replays gate/reducer. Session
metadata updates outside WS (initialSession/takeover) also synchronize scope.
Preview stays outside canonical state/messages/order and persistence.

One owned LaunchedEffect schedules the cached absolute nextExpiry using the
same relative monotonic clock as onMessage. Wakes recheck page epoch/physical
token; early wakes delay a strictly positive remaining interval. Render reads
only cached values. Stop/dispose/termination cancels expiry. A dead physical
connection rejects event and cursor delivery with an error: silently dropping
recovery events while acknowledging its cursor would lose canonical data.

Offline validation compiles 41 real production sources and executes 155 formal
tests, including real RT/listener/decoder and synthetic serialized-caller races
for native close during blocked recovery (nonempty event and empty cursor-only
branches). Actual Screen passed Kotlin PSI syntax and source/AST call mapping,
not Android/Compose symbol resolution. No SDK/Gradle/APK/platform org.json,
device sleep/background acceptance, network or model execution is claimed.
Compose temporary rendering is wired as pure-text siblings outside canonical
copy/share targets, including zero-row overlays. Screen/Messages syntax checks
do not resolve Compose symbols or replace an SDK build. Session raw input is
bounded to 16 frames / 1 MiB UTF-8 per frame; overflow closes its owner and
connection, discards queued data and fails recovery instead of ACKing dropped data.

The read-only runtime now delivers history/state APIs and live provisional
publication. A single recovery coordinator compensates every 30 seconds with
inventory, known-session metadata/state, and full reads for at most 32 watched
sessions, without cancelling healthy in-flight work. Live flushes are at most
10Hz; retries respect cooldown. Four active steps retain bounded candidate
chunks, at most 8192 IDs of 128 chars each per session and 256 KiB REST templates
per session. Only starts witnessed on the same physical stream admit prefixes;
only already-ACKed existing empty-text slots may carry them, using the original
sealed owner and baseline ticket. No delta becomes canonical text. REST rebase
renews previewId; normal ended/ACK races recalibrate locally. Disconnect/reset/
eviction releases candidates. Durable/unknown events keep conservative fences
and continuous changes can still delay sealing/inventory completion.

Windows/Web raw recovery queues are capped at 128 events / 8 MiB accounted
UTF-16 and frames at 1 Mi characters; overflow immediately fences the old callback
and closes the socket for recovery from the last processed cursor. Commit queues
flush synchronously before exceeding the budget; a single oversized HTTP recovery
event commits synchronously instead of staying queued. All lifecycle facts remain
ordered. Public share storage and legacy public reads strip only the reserved
marker; authenticated raw timeline remains available for client cold seeding.
Markers may persist in the database/backups: display expiry is not erasure.
No real OpenCode, model, device, browser/desktop E2E or long-running RSS acceptance
was executed. Read-only implementation completion does not enable P3 writes or
establish that the complete OpenCode integration is ready for daily use.

The session parser and source-identity anchors preserve fractional timestamps as
allowed by the upstream schema, without converting them to integers. Source
identity KV version 2 accepts finite, nonnegative JSON numbers up to the JS safe
integer ceiling; process IDs remain integer-only. Valid v1 integer anchors remain
readable and migrate on the next normal lifecycle write, not on construction.
The migration preserves generation, anchors and confirmation facts. Malformed
v1 data cannot smuggle fractional anchors into the legacy shape. Migration write
failure fences the source rather than granting continuity or discarding stored
anchors. Exact numeric comparison is used; there is no epsilon or truncation.
Actual native timestamp behavior still needs a source-continuity live probe.
