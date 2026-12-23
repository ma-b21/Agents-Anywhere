import type { Notice } from "@/features/dashboard/types"

type Scalar = string | number | boolean
type Value = Scalar | string[]
type Option = { value: string; label: string; description?: string }
export type FormField = {
  key: string
  type: "boolean" | "string" | "number" | "integer" | "multiselect"
  title?: string
  description?: string
  placeholder?: string
  when?: { key: string; op: "eq" | "neq"; value: Scalar }[]
  options?: Option[]
  required?: boolean
  custom?: boolean
  default?: Value
  minimum?: number
  maximum?: number
  minItems?: number
  maxItems?: number
  minLength?: number
  maxLength?: number
  format?: string
  pattern?: string
}

const textLimit = 16384
const validText = (x: unknown) => typeof x === "string" && [...x].length <= textLimit
const record = (x: unknown): x is Record<string, unknown> => !!x && typeof x === "object" && !Array.isArray(x)

// Interpret only the character classes supported by the connector. Native
// patterns must never be compiled as arbitrary JavaScript regular expressions.
function parsePattern(source: string) {
  const match = /^\^\[([A-Za-z0-9 _./:@-]{1,96})\](\+|\*|\{\d{1,5}(?:,\d{1,5})?\})?\$$/.exec(source)
  if (!match) return null
  const [, group = "", repeat] = match
  const allowed = new Set<string>()
  for (let i = 0; i < group.length; i++) {
    if (group[i + 1] === "-" && i + 2 < group.length) {
      if (!["a-z", "A-Z", "0-9"].includes(group.slice(i, i + 3))) return null
      for (let c = group.charCodeAt(i); c <= group.charCodeAt(i + 2); c++) allowed.add(String.fromCharCode(c))
      i += 2
    } else {
      if (group[i] === "-" && i && i !== group.length - 1) return null
      allowed.add(group.charAt(i))
    }
  }
  const bounds = !repeat ? [1] : repeat === "+" || repeat === "*"
    ? [repeat === "+" ? 1 : 0, textLimit] : repeat.slice(1, -1).split(",").map(Number)
  const [min = 1, max = min] = bounds
  if (min > max || max > textLimit) return null
  return (value: string) => value.length >= min && value.length <= max && [...value].every((c) => allowed.has(c))
}

function matchesFormat(text: string, format: string) {
  if ([...text].some((char) => char.charCodeAt(0) < 32 || /\s/.test(char))) return false
  if (format === "email") {
    const parts = text.split("@")
    const [name = "", domain = ""] = parts
    return text.length <= 254 && parts.length === 2 && /^[A-Za-z0-9.!#$%&'*+/=?^_\x60{|}~-]{1,64}$/.test(name) &&
      !name.startsWith(".") && !name.endsWith(".") && !name.includes("..") &&
      domain.split(".").every((s) => s.length <= 63 && /^[A-Za-z0-9](?:[A-Za-z0-9-]*[A-Za-z0-9])?$/.test(s))
  }
  if (format === "uri") return /^[a-z][a-z0-9+.-]*:/i.test(text)
  const day = text.slice(0, 10)
  const parsed = new Date(day)
  if (!/^\d{4}-\d\d-\d\d$/.test(day) || day.startsWith("0000") || !Number.isFinite(parsed.getTime()) ||
    parsed.toISOString().slice(0, 10) !== day) return false
  return format === "date" ? text === day : format === "date-time" &&
    /^T(?:[01]\d|2[0-3]):[0-5]\d:[0-5]\d(?:\.\d{1,6})?(?:Z|[+-](?:[01]\d|2[0-3]):[0-5]\d)$/.test(text.slice(10))
}

function validValue(field: FormField, value: unknown): value is Value {
  const option = (v: string) => !field.options || field.custom || field.options.some((o) => o.value === v)
  switch (field.type) {
    case "number":
    case "integer":
      return typeof value === "number" && Math.abs(value) <= Number.MAX_SAFE_INTEGER &&
        (field.type !== "integer" || Number.isSafeInteger(value)) &&
        value >= (field.minimum ?? Number.MIN_SAFE_INTEGER) && value <= (field.maximum ?? Number.MAX_SAFE_INTEGER)
    case "boolean":
      return typeof value === "boolean"
    case "multiselect":
      return Array.isArray(value) && value.length >= (field.minItems ?? 0) && value.length <= (field.maxItems ?? 128) &&
        new Set(value).size === value.length && value.every((v) => validText(v) && option(v))
    case "string":
      if (typeof value !== "string" || !option(value)) return false
      const size = [...value].length
      return size >= (field.minLength ?? 0) && size <= (field.maxLength ?? textLimit) &&
        (!field.pattern || !!parsePattern(field.pattern)?.(value)) && (!field.format || matchesFormat(value, field.format))
  }
}

export function readTypedForm(notice: Pick<Notice, "actions" | "interactionType">): FormField[] | null {
  const action = notice.actions.find((a) => a.actionId === "submit")
  const ui = action?.input?.uiSchema
  if (notice.interactionType !== "input_request" || notice.actions.length !== 1 ||
    ui?.component !== "typedForm" || ui.version !== 1 || !Array.isArray(ui.fields) ||
    ui.fields.length < 1 || ui.fields.length > 64) return null
  const seen = new Map<string, FormField>()
  for (const row of ui.fields) {
    if (!record(row) || typeof row.key !== "string" || !row.key || [...row.key].length > 128 ||
      seen.has(row.key) || ["constructor", "__proto__", "prototype"].includes(row.key) ||
      typeof row.type !== "string" || !["boolean", "multiselect", "string", "number", "integer"].includes(row.type) || "hidden" in row) return null
    const field = row as FormField
    for (const k of ["title", "description", "placeholder", "pattern", "format"]) {
      if (row[k] !== undefined && !validText(row[k])) return null
    }
    if (["custom", "required"].some((k) => row[k] !== undefined && typeof row[k] !== "boolean")) return null
    if (field.pattern !== undefined && !parsePattern(field.pattern)) return null
    if (field.format !== undefined && !["date", "date-time", "email", "uri"].includes(field.format)) return null
    if (field.options !== undefined || field.type === "multiselect") {
      if (!["string", "multiselect"].includes(field.type) || !Array.isArray(field.options) ||
        field.options.length > 128 || !field.options.every((o) => record(o) && validText(o.label) && validText(o.value) &&
          (o.description === undefined || validText(o.description))) ||
        new Set(field.options.map((o) => o.value)).size !== field.options.length) return null
    }
    if (field.when !== undefined && (!Array.isArray(field.when) || field.when.length > 32 ||
      !field.when.every((rule) => {
        if (!record(rule) || typeof rule.key !== "string" || (rule.op !== "eq" && rule.op !== "neq")) return false
        const prior = seen.get(rule.key)
        if (!prior || prior.type === "multiselect") return false
        return typeof rule.value === (prior.type === "integer" ? "number" : prior.type)
      }))) return null
    for (const [min, max, limit] of [
      [field.minLength ?? 0, field.maxLength ?? textLimit, textLimit],
      [field.minItems ?? 0, field.maxItems ?? 128, 128],
    ] as const) {
      if (!Number.isInteger(min) || !Number.isInteger(max) || min < 0 || min > max || max > limit) return null
    }
    const min = field.minimum ?? Number.MIN_SAFE_INTEGER
    const max = field.maximum ?? Number.MAX_SAFE_INTEGER
    if (!Number.isFinite(min) || !Number.isFinite(max) || min > max ||
      (field.default !== undefined && !validValue(field, field.default))) return null
    seen.set(field.key, field)
  }
  return [...seen.values()]
}

// Keep incomplete numeric input editable. A present map key with undefined
// means the user explicitly cleared an optional default.
export type TypedDraft = { value?: Value; custom?: string }
export type DraftMap = Map<string, TypedDraft>

// Number() silently rounds long fractions and underflows small exponents.
// For integer fields require all discarded base-10 digits to be zero.
function numericAnswer(raw: string, integer: boolean): number | undefined {
  if (raw.length > 512 || !/^[+-]?(?:\d+(?:\.\d*)?|\.\d+)(?:[eE][+-]?\d+)?$/.test(raw)) return
  const [base, exponent = "0"] = raw.split(/[eE]/)
  const fraction = (base!.split(".")[1] ?? "").length
  const shift = Number(exponent) - fraction
  if (shift < -1024 || shift > 512) return
  const digits = base!.replace(/[-+.]/g, "")
  const value = Number(raw)
  if (value === 0 && /[1-9]/.test(digits)) return
  if (integer && shift < 0 && /[1-9]/.test(digits.slice(shift))) return
  return value
}

export function evaluateFields(fields: FormField[], previous: DraftMap) {
  const drafts: DraftMap = new Map()
  const accepted = new Map<string, Value>()
  const invalid = new Set<string>()
  for (const field of fields) {
    if (field.when && !field.when.every((rule) => accepted.has(rule.key) &&
      ((accepted.get(rule.key) === rule.value) === (rule.op === "eq")))) continue
    const draft = previous.get(field.key) ?? {
      value: field.default ?? (field.type === "multiselect" && field.required && !field.minItems ? [] : undefined),
    }
    drafts.set(field.key, draft)
    let value = draft.value
    if (field.type === "multiselect" && field.custom && draft.custom) {
      value = [...(Array.isArray(value) ? value : []), ...draft.custom.split(/\r?\n/).filter(Boolean)]
    } else if ((field.type === "integer" || field.type === "number") && typeof value === "string") {
      if (!value.trim()) value = undefined
      else value = numericAnswer(value, field.type === "integer") ?? value
    }
    if (value === undefined && !field.required) continue
    if (!validValue(field, value)) invalid.add(field.key)
    else accepted.set(field.key, value)
  }
  const answers = Object.fromEntries(accepted)
  const tooLarge = new TextEncoder().encode(JSON.stringify({ answers })).length > 65536
  return { drafts, invalid, tooLarge, payload: invalid.size || tooLarge ? null : { answers } }
}
