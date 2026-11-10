# Independent typedForm v1

This is an additive, restricted interaction component, not a replacement for
Codex `inputRequest` v1. Its shape models are defined in
`server/agent_server/core/typed_forms.py`, with a deterministic generated copy
in `connector/connector/runtime_protocol/typed_forms.py`. Both packages already
depend on Pydantic; neither copy imports FastAPI or Server business code.

## Wire shape

`typed_form_action(form)` builds a submit action whose `input.uiSchema` is:

```json
{
  "component": "typedForm",
  "version": 1,
  "fields": [
    {"key": "enabled", "type": "boolean", "required": true, "default": false},
    {"key": "count", "type": "integer", "minimum": 0, "maximum": 10},
    {
      "key": "detail", "type": "string", "required": true,
      "when": [{"key": "enabled", "op": "eq", "value": true}]
    }
  ]
}
```

The action response `input` is `{"answers":{"enabled":false,"count":0}}`.
Use field **key**, not title; option **value**, not label. Do not stringify
numbers, booleans or arrays. The notice/context carries native form identity
and session binding separately; the UI definition does not establish ownership.

Supported field types are string, number, integer, boolean and multiselect.
Common fields are key, optional title/description, required (default false),
and when (default empty). String has options, custom (default false),
minLength/maxLength, pattern, format, placeholder and visible default.
Number/integer has minimum/maximum/default. Multiselect has options,
custom/minItems/maxItems/default. Boolean has a visible default.
Optional descriptor properties may be null, meaning absent; **answer values
cannot be null**. Unknown properties/types and unsupported versions are rejected,
not silently discarded.

## Meaning beyond JSON Schema

- `parse_typed_form` validates the bounded definition, unique keys and option
  values, bounds, defaults and conditions. `validate_typed_answers` validates
  submitted answers against that definition. These helpers are the supported
  ingress entry points; direct Pydantic construction alone omits payload-byte
  limits. The exported JSON Schema/TS describes shape, not all these semantics.
- Conditions only refer to earlier scalar fields; no self/forward/cyclic
  references or multiselect dependencies. A condition value must have the
  dependency's type. AND all conditions. If the dependency is absent/inactive,
  **both eq and neq are false**. Boolean and numeric types are distinct;
  numeric `1` and `1.0` compare equal. Only validated active answers participate.
- Missing active required fields fail. Present `false`, `0`, `[]` and `""` are
  answers, subject to explicit bounds; required does not imply nonempty. Use
  minLength/minItems to require content. Unknown and inactive/stale answers fail.
  Clients clear inactive drafts when conditions change, including downstream
  chains, and do not include them in the submitted answers.
- Defaults are validated but never silently applied to answers. Clients may
  initialize **visible** defaults as explicit drafts, including false/0/[], and
  must re-evaluate conditions. Omitted optional defaults do not activate dependents;
  omitted required fields fail even if a default exists.
- String options absent means free text; present means choose a value, unless
  custom is true. Multiselect is a unique string array, not joined text.
- Numbers must be finite JSON numbers within ±9007199254740991. Integer values
  must be mathematically whole; strings such as `"NaN"`/`"Infinity"`, booleans
  and numeric strings are not numbers. This is deliberately narrower than the
  native 2.2.5 schema; unsupported native definitions fall back to native UI.
- Definitions/action schemas do not authorize writes. Normal session/runtime
  binding, takeover and the per-request [client feature gate](./client-features.md)
  still apply. Connector must re-read/revalidate current native facts before
  submitting; never trust a client's schema or context as the definition.

## Bounded patterns, formats and payloads

Patterns are **not arbitrary regular expressions**. The only accepted grammar
is `^[class]quantifier$`: ASCII letter/digit literals, space, `_ . / : @ -`,
ranges A-Z/a-z/0-9, and one optional `+`, `*`, `{n}` or `{m,n}`. A literal hyphen
must be at a class edge. No escapes, lookarounds, alternation, nested groups or
backreferences. Validation uses a character-set/length check, never a remote
regex engine. Unsupported patterns reject the whole definition for native
handling; constraints are not silently stripped.

Formats are bounded local checks: email is an ASCII addr-spec subset, URI
requires an absolute scheme, date is ISO YYYY-MM-DD, date-time is ISO with
seconds, explicit timezone and optional 1–6 fractional digits. No DNS, fetch,
navigation or external schema references. These are advisory restricted checks,
not a promise to reproduce every native/Zod/RFC edge case; native validation
remains authoritative. URLs entered as strings are data, never opened here.

Limits: 64 fields, 32 conditions per field, 128 options/selected values,
128-code-point keys, 512-code-point titles/labels/placeholders, 4096-code-point
descriptions, 16384-code-point answer strings, 128-code-point patterns.
Definition JSON is at most 128 KiB and answer JSON at most 64 KiB in UTF-8
(using the helpers' deterministic Python encoder, including whitespace).
Clients must count Unicode code points, not UTF-16 code units. Reserved JS
prototype keys are unsupported. Errors from ingress helpers never echo supplied
answers/hidden native data. HTTP body/transport limits are separate concerns.
Clients must still use Map or null-prototype answer dictionaries with explicit
own-property checks; rejecting three reserved keys is not a general solution
for every inherited JavaScript property name.

## Native-only boundaries and rollout

No hidden fields, native metadata or external URLs belong in the public
definition. A projector must filter hidden values **before** constructing a
notice; this module is not a redactor. Hidden/default injection stays local to
Connector and requires P0b evidence. Conditions that cannot be projected
without revealing a hidden value fall back to native handling for the whole
form. External/future fields and the native global session sentinel likewise
stay native-only, with a safe generic explanation and no global broadcast.

Old clients must retain a generic blocking title/body directing users to upgrade
or use the native client. Their inputRequest parser must not interpret typedForm
as v1, and the Server feature gate prevents their empty generic submissions.
Unknown-component fallback is not interactive support.

P1b-2 only supplies contracts/helpers/fixtures/generated types. It does not wire
native form projection, Server notice-response dispatch, reliable notice ACK,
or client widgets. P4b binds/validates native submissions, P1b-3/P2 handle reliable
notices, and P5/P6/P7 implement Android/Windows/Web. Do not advertise opencode-ui-v1
or claim OpenCode UI support on the strength of this contract alone.

## Regeneration and tests

From `server`, using the isolated development interpreter:

```text
python -m scripts.export_typed_form_module
python -m scripts.export_typed_form_module --check
python -m scripts.export_protocol_schemas
```

Then run each frontend's existing `protocol:generate` / `protocol:check`.
Never edit generated Python/schema/TS manually. The module has a normalized-LF
source SHA256; freshness tests prevent divergent Server/Connector validators.
Shared `contracts/protocol/1.0/typed-form-cases.json` contains semantic cases,
separate from shape fixtures. Test both packages, schema freshness, standalone
import and old inputRequest compatibility. Offline tests do not prove native
OpenCode acceptance, real UI operation or a complete stable release.
The targeted `typed-form-contract.yml` workflow checks generated Python, both
module copies and protocol schemas on relevant changes; it is not native E2E,
and a local pass does not claim that a hosted CI run has already completed.
Its Pydantic generator version is pinned to 2.14.1 for byte-exact schema
freshness; this does not change either package's runtime dependency range.
