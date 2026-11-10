# Optional Agent and contextual model catalogs

This is an additive protocol 1.0 extension. `catalog.agent` is independent of
`catalog.permission`; an Agent ID is not a permission or a safety guarantee.
Existing runtimes need not implement it and return `runtime_unsupported`.

## Request paths

- `GET /api/v2/connectors/{connectorId}/runtimes/{runtimeId}/catalogs/agent`
- `GET /api/v2/sessions/{sessionId}/runtime/catalogs/agent`
- The corresponding existing `/catalogs/model` paths accept optional context.

Connector paths accept optional `cwd`, `query`, `limit` (1–200, default 200), and
`refresh` (boolean). Session paths accept `query`, `limit`, and `refresh`;
their session/native-session/cwd facts come from the authorized stored binding,
never caller query parameters. All paths retain normal account and Connector
authorization. These are reads, not session creation or takeover operations.

The Connector RPC is `runtime.agentCatalog`; `runtime.modelCatalog` retains its
old global request shape and also accepts contextual requests. Example:

```json
{
  "runtime": "opencode",
  "runtimeId": "rti_work",
  "cwd": "D:/project",
  "sessionId": "aa_session",
  "externalSessionId": "ses_native",
  "query": "plan",
  "limit": 100,
  "refresh": true
}
```

`externalSessionId` requires `sessionId`. Contextual RPCs reject unknown fields,
non-boolean refresh, invalid limits, empty/NUL strings, and unbounded inputs
(cwd ≤32768 characters, query/session IDs ≤512). For a session request, the
runtime must resolve its actual native context before using a supplied cwd.

## Response and compatibility

The response contains `catalog` with runtime, runtimeId, nonnegative safe-integer
revision, optional context, and agents. Each Agent has `id`, `displayName`,
`selectionId`, optional description, and metadata containing enabled/disabled
state. Duplicate IDs or selection IDs are invalid. The Server rejects an Agent
catalog whose runtime/instance differs from the authorized request binding.
The generated JSON Schema checks the wire structure; uniqueness of `id` and
`selectionId` is an additional Server model/business validation, not a promise
that a schema-only consumer enforces those cross-item rules.

Public context is `{ "cwd": "D:/project", "sessionId": "aa_session" }`;
either member can be null. The native session ID is not copied into this echo.
Context describes the resolved catalog scope; revision describes that scope's
content, **not response ordering**. Clients must separately track local request
generations and reject stale/context-mismatched responses. Query/limit and
configuration generation must also be considered by any runtime cache.

These contextual catalogs are queried per request and must not be persisted
through the old global catalog-update table or notifications. P4a supplies the
OpenCode bounded cache, TTL, invalidation, and resolved-context implementation.

`AgentRuntime.list_model_catalog(query, limit)` remains unchanged. Its new
`list_model_catalog_for_context(context, query, limit, refresh)` defaults to the
legacy method, so old Providers do not receive new keywords. A legacy/global
model response omits context, even for a contextual request; clients must not
treat that fallback as a proven project-scoped catalog. The new
`list_agent_catalog` defaults to unsupported. Existing Codex inputRequest,
permission and model semantics are not changed.

Canonical JSON Schemas are generated from Server models, and Windows/Web
types from those Schemas. Old model fixtures must still round-trip without
introducing a `context: null` member. P1a does not register an OpenCode Provider
or enable writes; typed forms, reliable notice ACKs and write feature gates are
separate P1 work.
