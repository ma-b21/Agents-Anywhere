# OpenCode noticeSnapshot v1

Optional read-only authority envelope on `session.notices`, forwarded by Server
to both session snapshot and runtime/notices responses. Legacy runtimes keep
`get_session_notices`; `get_session_notice_snapshot` defaults to `None`.

The envelope has `version: 1`, exact `scope` (`runtime: opencode`, `runtimeId`,
`sessionId`, `sourceNamespace`), a 64-lowercase-hex `leaseId`, `complete: true`,
the complete pending `notices` list, and `watermarks` containing
`noticeId/revision/settled` facts. An empty list is valid authority **only inside
this validated envelope**. `noticeSnapshot: null` or an absent field means no
authority; an accompanying compatibility `notices: []` must not clear old cards.

Connector copies pending notices and watermarks atomically under the outbox
lock, from one persisted, calibrated view. All current entries must be ACKed.
Cold start, disconnected/reconcile-required state, or dirty/in-flight intent
raises `notice_snapshot_not_ready`; reading never mutates the outbox, rotates
the lease, flushes or triggers native recovery. Pending delivery is not loss of
native calibration. A later drain can make the same lease readable again.

There must be exactly one non-settled watermark of the same revision for every
pending notice, and vice versa. Terminal bodies are omitted, but sticky settled
facts survive compaction and lease changes. New interactions need new native
IDs; a higher revision does not reopen a settled identity.

Server validates raw JSON before coercion, binds scope to the authorized
session, and checks the live lease under the same session lock as delivery.
Every current Server guard must have the same revision/settled watermark.
Every pending notice needs a current guard with the exact original-JSON digest
and non-settled revision. Compacted settled facts may have no current guard.
Redis validation uses document+lock WATCH, the watched connection's run_id,
and a read-only PING EXEC; it does not admit/reset/renew the guard or call the
store's write-buffer-flushing revision fence. Missing/expired/replaced lease,
epoch change, omitted/newer/conflicting guard, or unacknowledged content makes
the envelope unavailable. No notice content is stored by this read operation.

Budgets: 512 pending, 4,608 watermarks (512 entries + 4,096 compacted facts),
128 KiB per notice, 8 MiB canonical UTF-8 envelope, JSON depth 128, safe positive
integer revisions. Over-budget fails explicitly, never truncates into complete
authority. Default outbox has its own stricter 4 MiB persisted-state budget.
The standalone validator is generated from Server into Connector; the exporter
supports `--check`, and contract CI checks freshness and both offline suites.

Compatibility `notices` and the envelope are generated from the same view in
one RPC. Instance wrappers verify scope without rewriting bodies. Raw digest
validation must happen before NoticeIn defaults/filtering or event metadata
injection; public responses may then normalize NoticeIn fields.
Server also revalidates the normalized public envelope against the same budgets;
default injection that pushes an item/envelope over its limit fails authority
instead of returning a complete snapshot that clients would have to reject.

This is not a native event replay cursor, durable Server notice storage, or a
frontend delivery ACK. A live event can race after the Server read. P5–P7 must
atomically consume the complete set with revision/settled watermarks, reject
late snapshots that would regress newer events, and fence obsolete leases.
Random leases are not sortable: a different lease alone is not evidence that
an asynchronously arriving snapshot is newer. Admission/reset alone must not
clear old cards, and recovery failure must not synthesize an empty baseline.
No frontend behavior or native OpenCode interaction is enabled by this stage.
