"use client"

import * as React from "react"
import { useTranslations } from "next-intl"
import { Button } from "@/components/ui/button"
import { Input } from "@/components/ui/input"
import { evaluateFields, type FormField, type TypedDraft } from "./opencode-typed-form"

type Props = {
  title: string
  fields: FormField[]
  disabled: boolean
  onSubmit: (payload: Record<string, unknown>) => void
}

export function TypedFormView({ title, fields, disabled, onSubmit }: Props) {
  const t = useTranslations("opencode")
  const session = useTranslations("dashboard.session")
  const [state, setState] = React.useState(() => evaluateFields(fields, new Map()))
  const prefix = React.useId()
  const change = (key: string, draft: TypedDraft) => {
    setState((current) => evaluateFields(fields, new Map(current.drafts).set(key, draft)))
  }
  return (
    <div className="space-y-4 rounded-xl border bg-card p-4 text-sm shadow-sm">
      <h3 className="font-medium whitespace-pre-wrap break-words">{title}</h3>
      {fields.map((field, index) => {
        const draft = state.drafts.get(field.key)
        if (!draft) return null
        const { value } = draft
        const label = field.title || field.key
        const setDraft = (next: TypedDraft) => change(field.key, next)
        const multi = field.type === "multiselect"
        const options = field.type === "boolean"
          ? [{value: true, label: t("yes")}, {value: false, label: t("no")}]
          : field.options
        const selected = Array.isArray(value) ? value : []
        const initialCustom = selected.filter((item) => !field.options?.some((o) => o.value === item))
        const singleCustom = typeof value === "string" && (draft.custom !== undefined || !field.options?.some((o) => o.value === value))
        const invalid = state.invalid.has(field.key) && (value !== undefined || Boolean(draft.custom))
        return (
          <fieldset key={field.key} className="min-w-0 space-y-2" disabled={disabled}>
            <legend className="mb-1 whitespace-pre-wrap break-all font-medium">{label}{field.required ? " *" : ""}</legend>
            {field.description ? <p className="whitespace-pre-wrap break-words text-xs text-muted-foreground">{field.description}</p> : null}
            {options ? (
              <div className="space-y-1.5">
                {options.map((option) => (
                  <label key={String(option.value)} className="flex items-start gap-2 rounded-md border px-3 py-2 has-checked:border-primary">
                    <input type={multi ? "checkbox" : "radio"} name={prefix + "-" + index} className="mt-1 shrink-0"
                      checked={multi ? selected.includes(String(option.value)) : !singleCustom && value === option.value}
                      onChange={(event) => {
                        if (!multi) return setDraft({value: option.value})
                        const next = event.target.checked ? [...selected, String(option.value)]
                          : selected.filter((v) => v !== option.value)
                        setDraft({...draft, value: next})
                      }} />
                    <span className="break-all">{option.label || String(option.value)}
                      {"description" in option && option.description ? (
                        <span className="block text-xs text-muted-foreground">{option.description}</span>
                      ) : null}
                    </span>
                  </label>
                ))}
                {field.custom && multi ? (
                  <textarea className="w-full rounded-md border bg-transparent p-2" aria-label={t("customList")}
                    placeholder={t("customList")} value={draft.custom ?? initialCustom.join("\n")}
                    onChange={(e) => setDraft({
                      value: selected.filter((item) => !initialCustom.includes(item)), custom: e.target.value,
                    })} />
                ) : field.custom ? (
                  <Input aria-label={t("custom")} placeholder={field.placeholder || t("custom")}
                    value={singleCustom ? value : ""}
                    onChange={(e) => setDraft({value: e.target.value, custom: e.target.value})} />
                ) : null}
              </div>
            ) : (
              <Input aria-label={label} aria-invalid={invalid} autoComplete="off"
                inputMode={field.type === "string" ? "text" : "decimal"}
                placeholder={field.placeholder || field.format || field.pattern}
                value={String(value ?? "")} onChange={(event) => setDraft({value: event.target.value})} />
            )}
            {invalid ? <p role="alert" className="text-xs text-destructive">{t("invalid")}</p> : null}
            {!field.required ? (
              <Button variant="ghost" size="sm" type="button" onClick={() => setDraft({})}>{t("omit")}</Button>
            ) : null}
          </fieldset>
        )
      })}
      {state.tooLarge ? <p role="alert" className="text-xs text-destructive">{t("tooLarge")}</p> : null}
      <div className="flex justify-end">
        <Button type="button" disabled={disabled || !state.payload} size="sm"
          onClick={() => { if (state.payload) onSubmit(state.payload) }}>
          {session("inputRequestSubmit")}
        </Button>
      </div>
    </div>
  )
}
