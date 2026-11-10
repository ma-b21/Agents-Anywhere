# OpenCode 2.2.5 local read transport

The internal Python client implements the pinned `/api` GET and live SSE
transport. P2a does not register a Provider or enable session synchronization.
The fixed upstream source and synthetic fixtures are in
`contracts/opencode/2.2.5/` and `connector/tests/fixtures/opencode/2.2.5/`.

## Connection and discovery

`OpenCodeEndpoint` accepts an HTTP(S) origin on `127.0.0.0/8` or `::1`.
`localhost` is normalized to `127.0.0.1` without DNS. Paths, credentials in URLs,
remote names, scoped/mapped IPv6, queries, fragments and malformed authorities
are rejected. Default ports are normalized. Basic credentials are validated as
UTF-8; passwords are excluded from the endpoint and registration representations.
The manual helper resolves a `passwordEnv` reference on the Connector.

`registration_path` uses the explicit absolute path, or
`XDG_STATE_HOME/opencode/service.json`, falling back to
`<user>/.local/state/opencode/service.json` when XDG is absent or empty.
UNC/device paths are rejected before filesystem access. `read_registration`
reads a regular file with a 64 KiB limit and checks the opened handle again.
It never scans for, rewrites or removes registration files.

`probe_service` requests `/api/info` on the exact resolved endpoint. A discovered
service must match the registered pid and optional version. Only the exact
version string `2.2.5` is compatible; other valid versions return diagnostics.
Advertised URLs and temporary paths are not followed or copied into the probe.
Connection health alone is not proof of source continuity. The later Provider
must verify its persistent generation and native-session anchors before ingest.

## Budgets and errors

| Resource | Default |
| --- | --- |
| Successful JSON response | 8 MiB, counted while streaming |
| JSON nesting | 128 levels |
| SSE frame, including lines/comments | 2 MiB |
| Encoded request URL | 64 KiB |
| Query entries, after array expansion | 128 |
| Pagination | 1,000 pages / 100,000 items |
| Opaque cursor | 8,192 characters, also subject to URL budget |
| Connect / write / pool timeout | 5 seconds |
| JSON read / SSE read timeout | 30 / 90 seconds |
| Error body read | Zero bytes |

The client disables environment proxies and redirects. It requests identity
encoding and rejects compressed responses. Errors expose fixed codes and,
where appropriate, an HTTP status or safe upstream code. They do not retain
the original exception chain, request object or response body. Invalid JSON,
duplicate keys, non-finite numbers, invalid UTF-8 and lone surrogates fail.
Closing attempts all tracked responses and the HTTP pool even if an individual
cleanup fails; cancellation is propagated to the owning lifecycle.

## Pages and events

Page methods preserve the native `data` / `cursor` envelope. Session pages start
in descending order, messages in ascending order; cursor requests omit order.
Iterators detect repeated cursors, malformed envelopes and exceeded budgets.
The pinned schema permits the terminal `next` key to be absent as well as null;
unknown cursor keys still fail rather than turning a misspelling into completion.
HTTP/network/JSON failures are explicit `opencode_incomplete_snapshot` errors.
Consumers may process pages incrementally, but only successful iterator
completion proves transport pagination ended. The Provider must separately
verify native archive/child filters and publication ACKs before reporting a
complete inventory. No history is accumulated by the iterator itself.

P2c source verification confirms that omitting both `archived` and `parentID`
includes both archive states and roots/children; no extra location/project
filter is added by this client. Runtime code must start an inventory without a
caller-supplied cursor (which may encode filters), reconcile the live window,
and receive all publication ACKs before claiming business-level completeness.
`session_detail` preserves `{data: Session.Info}`; the source-anchor callback
explicitly unwraps it before handing the inner Info to SourceIdentityStore.

SSE parsing supports byte-split UTF-8, CR/LF/CRLF, comments, BOM and multiline
data. Unknown native event types are preserved for the projector to handle.
An event ID does not enable replay: no `Last-Event-ID` is sent. EOF, invalid
frames or disconnects require native reconciliation by the later sync layer.
The client does not reconnect, infer execution completion or update checkpoints.

P2a tests use injected transports and temporary registrations. They do not
establish real service, model, TUI or Windows installation compatibility.
