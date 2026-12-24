"use client"

import * as React from "react"
import { useTranslations } from "next-intl"
import { toast } from "sonner"

import { Button } from "@/components/ui/button"
import { dashboardApi } from "@/features/dashboard/api"
import { cliOffer, watchCliUpdate } from "@/features/dashboard/cli-update"

type Props = { token: string; connectorId: string; runtimeId: string; compact?: boolean }

export function CliUpdatePrompt({ token, connectorId, runtimeId, compact }: Props) {
  const t = useTranslations("dashboard.device")
  const [offer, setOffer] = React.useState<ReturnType<typeof cliOffer>>(null)
  const [dismissed, dismiss] = React.useState<string>()
  const handle = React.useRef<ReturnType<typeof watchCliUpdate> | null>(null)
  React.useEffect(() => {
    setOffer(null)
    const watcher = watchCliUpdate(
      (version) => dashboardApi.connectorCliUpdate(token, connectorId, runtimeId, version),
      setOffer,
      () => toast.error(t("cliUnavailable")),
    )
    handle.current = watcher
    return () => { handle.current = null; watcher.stop() }
  }, [token, connectorId, runtimeId, t])

  if (!offer || (compact && dismissed === offer.version)) return null
  const action = offer.state === "available" || offer.state === "failed"
  const message = offer.state === "installing" ? t("cliDownloading")
    : offer.state === "ready" ? t("cliRestart")
    : offer.state === "failed" ? t("cliFailed")
    : t("cliAvailable")
  return (
    <div role="status" className={compact
      ? "mx-auto mb-1 flex max-w-3xl flex-wrap items-center gap-x-2 rounded-lg border bg-background px-3 py-1 text-xs shadow-sm"
      : "mt-1 flex flex-wrap items-center gap-x-2 text-xs"}>
      <span>Codex CLI {offer.currentVersion} → {offer.version}</span>
      <span className="text-muted-foreground">{message}</span>
      {action ? (
        <Button type="button" size="sm" className="h-7 text-xs"
          onClick={() => handle.current?.install(offer.version)}>
          {offer.state === "failed" ? t("cliRetry") : t("cliUpdate")}
        </Button>
      ) : null}
      {compact && offer.state !== "installing" ? (
        <Button type="button" variant="ghost" size="sm" className="h-7 text-xs"
          onClick={() => dismiss(offer.version)}>{t("cliLater")}</Button>
      ) : null}
    </div>
  )
}
