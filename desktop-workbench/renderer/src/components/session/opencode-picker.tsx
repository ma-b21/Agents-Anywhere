"use client"

import * as React from "react"
import { Check, ChevronDown, Loader2, RefreshCw } from "lucide-react"
import { useTranslations } from "next-intl"
import { dashboardApi } from "@/features/dashboard/api"
import { Button } from "@/components/ui/button"
import { Popover, PopoverContent, PopoverTrigger } from "@/components/ui/popover"
import { Input } from "@/components/ui/input"
import { matchesCatalog, modelName, projectKey, type OpenCodeChoices, type OpenCodeOption, type OpenCodeScope } from "./opencode-selections"

type Props = {
  scope: OpenCodeScope
  token: string
  value: OpenCodeChoices
  onChange: (change: OpenCodeChoices) => void
  disabled?: boolean
}

type Options = { agent: OpenCodeOption[]; model: OpenCodeOption[] }

export function OpenCodePicker(props: Props) {
  return <ProjectPicker key={projectKey(props.scope)} {...props} />
}

function ProjectPicker({ scope, token, value, onChange, disabled }: Props) {
  const t = useTranslations("opencode")
  const [open, setOpen] = React.useState(false)
  const [search, setSearch] = React.useState("")
  const [refresh, setRefresh] = React.useState(0)
  const [state, setState] = React.useState<Options | "loading" | "error">("loading")
  const generation = React.useRef(0)
  const force = React.useRef(false)
  const { connectorId, runtimeId, sessionId, cwd } = scope
  React.useEffect(() => {
    const request = ++generation.current
    if (!open || disabled) return
    const context = { connectorId, runtimeId, sessionId, cwd }
    setState("loading")
    const timer = window.setTimeout(() => {
      const bypass = force.current
      force.current = false
      void dashboardApi.getOpenCodeCatalogs(token, context, search.trim(), bypass)
        .then(({ agents, models }) => {
          if (generation.current !== request) return
          if (!matchesCatalog(context, agents) || !matchesCatalog(context, models)) {
            setState("error")
            return
          }
          setState({
            agent: agents.agents.filter((a) => a.metadata?.enabled !== false),
            model: models.models.flatMap((m) => m.selectionId && m.metadata?.enabled !== false
              ? [{ selectionId: m.selectionId, displayName: m.displayName }] : []),
          })
        })
        .catch(() => { if (generation.current === request) setState("error") })
    }, search ? 200 : 0)
    return () => { generation.current++; window.clearTimeout(timer) }
  }, [connectorId, runtimeId, sessionId, cwd, token, open, disabled, search, refresh])

  return (
    <Popover open={open && !disabled} onOpenChange={(next) => {
      setOpen(next)
      if (!next) setSearch("")
    }}>
      <PopoverTrigger asChild>
        <Button type="button" size="sm" variant="ghost" disabled={disabled}
          className="min-w-0 max-w-60 gap-1 text-muted-foreground" aria-label={t("choose")}>
          <span className="truncate">{[value.agent, modelName(value.model)].filter(Boolean).join(" · ") || t("choose")}</span>
          <ChevronDown className="size-3.5 shrink-0" />
        </Button>
      </PopoverTrigger>
      <PopoverContent align="start" className="w-[min(22rem,85vw)] space-y-2 p-3">
        <div className="flex items-center gap-2">
          <Input value={search} maxLength={512} placeholder={t("search")} aria-label={t("search")}
            onChange={(event) => { setState("loading"); setSearch(event.target.value) }} />
          <Button type="button" size="icon" variant="ghost" aria-label={t("refresh")}
            onClick={() => { force.current = true; setRefresh((count) => count + 1) }}>
            <RefreshCw className="size-4" />
          </Button>
        </div>
        {state === "loading" ? <Loader2 className="mx-auto my-5 size-4 animate-spin" />
          : state === "error" ? <p role="alert" className="p-2 text-sm text-destructive">{t("catalogError")}</p>
          : <div className="max-h-[min(55vh,24rem)] space-y-2 overflow-y-auto">
              {(["agent","model"] as const).map((kind) => (
                <div key={kind} role="group" aria-label={t(kind)}>
                  <p className="px-2 py-1 text-xs font-medium text-muted-foreground">{t(kind)}</p>
                  {!state[kind].length ? <p className="px-2 py-1.5 text-xs text-muted-foreground">{t("empty")}</p> : null}
                  {state[kind].map((item) => (
                    <button type="button" key={item.selectionId} aria-pressed={value[kind] === item.selectionId}
                      className="flex w-full items-center gap-2 rounded-md px-2 py-1.5 text-left text-sm break-all hover:bg-accent aria-pressed:bg-accent"
                      onClick={() => { onChange({[kind]: item.selectionId}); setOpen(false); setSearch("") }}>
                      <Check className={value[kind] === item.selectionId ? "size-4 shrink-0" : "size-4 shrink-0 opacity-0"} />
                      {item.displayName}
                    </button>
                  ))}
                </div>
              ))}
            </div>}
      </PopoverContent>
    </Popover>
  )
}
