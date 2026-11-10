# OpenCode read projections

The adapter targets the pinned 2.2.5 schema. These are internal, pure projections;
they do not subscribe, publish, commit checkpoints, register a Provider, or enable
writes. Transport completion alone is not a reconciled inventory.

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

The revision is a deterministic content digest of projected facts. It is not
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

## Remaining integration requirements

No history, notice projection or complete synchronization is delivered here.
The runtime still needs bounded timeline/event projection, receipt-specific
checkpointing, source-generation isolation on persistence, pending reconciliation,
recovery scheduling and default registration gates.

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
