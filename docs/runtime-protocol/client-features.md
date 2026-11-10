# Per-request OpenCode UI compatibility gate

`X-AA-Client-Features` is a non-secret, per-request client compatibility claim.
It is not authentication, permission, takeover, or proof of native runtime
support. Normal authorization, capability, source, state and configuration
checks continue to apply after admission.

## Header and error contract

Clients that have completed the OpenCode UI adaptation send:

```http
X-AA-Client-Features: opencode-ui-v1
```

The header is a comma-separated list of case-sensitive lowercase ASCII feature
tokens (`[a-z][a-z0-9-]{0,63}`). Space/tab padding around tokens is allowed.
Repeated HTTP header lines combine as one list. Duplicate tokens are harmless;
valid unknown tokens are ignored. The complete list is limited to 1024 ASCII
bytes, including separators, and 32 tokens before de-duplication. Empty tokens,
invalid characters, unsupported capitalization and oversized lists fail closed
for OpenCode. Other runtime types do not require or interpret this claim.

Missing, malformed or insufficient claims return HTTP 409:

```json
{
  "detail": {
    "code": "client_upgrade_required",
    "message": "Upgrade this client to use OpenCode, or continue in the native client.",
    "requiredFeatures": ["opencode-ui-v1"]
  }
}
```

The error does not echo the supplied header. A successful request does not
enable later requests for the account or session: every write is checked again.
Clients must only advertise the feature after implementing the associated UI,
not merely to suppress this error. Android/Windows/Web add it in their complete
adaptation stages; P1b-1 intentionally does not let existing clients claim it.

## Authorization and coverage

The gate runs after authentication and owned session/Connector lookup. Named
runtime instances are checked against their stored binding with
`ensure_session_routable(ensure_running=False)`, before any runtime activation,
business operation, attachment persistence, or takeover mutation. Type-equal
legacy identities retain their existing routing rules. Caller query parameters
cannot override the stored session type; a create request with a mismatched
instance/type is rejected before feature admission.

All paths below are relative to `/api/v2`:

| Operation | Method and path |
| --- | --- |
| Bind an existing native session | `POST /sessions` |
| Create and send the first message | `POST /sessions/create-and-start` |
| Send, including after a separate bind | `POST /sessions/{id}/runtime/messages` |
| Steer | `POST /sessions/{id}/runtime/steer` |
| Interrupt | `POST /sessions/{id}/runtime/interrupt` |
| Enable or release takeover | `POST` / `DELETE /sessions/{id}/takeover` |
| Selection update | `PATCH /sessions/{id}/runtime/selections` |
| Native command | `POST /sessions/{id}/runtime/commands` |
| Respond to any notice action, including cancellation | `POST /sessions/{id}/runtime/notices/{noticeId}/respond` |

Reads, read-only synchronization and AA-only metadata (pin/archive/read) do not
require the feature. Local files and terminals are existing Connector tools,
not newly enabled OpenCode native session operations; this gate does not grant
or replace their authorization. The existing CORS configuration allows the
custom header, including credentialed preflights from authorized origins.

## Evidence boundary

Tests cover real rejection handlers for all ten writes, dependency admission,
actual `DeviceRuntimeService` read-only binding and type rejection, an actual
`SessionRunService` read-only rejection, original creation Body schemas, and real
app CORS middleware. Dependency-admission tests replace operation handlers and
do not prove native OpenCode execution. Existing business-route regression is
separate. This gate alone does not implement typedForm, reliable notice ACKs,
OpenCode Providers, or a completed client UI.
