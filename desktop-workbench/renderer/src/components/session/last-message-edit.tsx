"use client"

import * as React from "react"
import { Pencil, X } from "lucide-react"
import { useTranslations } from "next-intl"
import { toast } from "sonner"

import { Button } from "@/components/ui/button"
import { Textarea } from "@/components/ui/textarea"
import type { LastMessageEdit, ProtocolCapabilitySet, TimelineItem } from "@/features/dashboard/types"
import { extractAttachments, stripInjectedAttachmentMentions } from "@/features/dashboard/attachments"
import { createClientId } from "@/lib/id"
import { CAPABILITY, capabilityIsUsable, findCapability } from "./capabilities"
import { isOptimisticTimelineItem } from "./optimistic-timeline"
import { messageText } from "./session-utils"

export function lastEditableMessage(items: TimelineItem[], sessionId: string, runtime?: string) {
  // Never skip over an ineligible, optimistic or steering input to an older turn.
  let index = items.length - 1
  while (index >= 0 && items[index]?.role !== "user") index--
  const item = items[index]
  if (!item || item.sessionId !== sessionId || item.type !== "message" || !item.id ||
    item.source.runtime !== runtime || isOptimisticTimelineItem(item)) return null
  if (runtime === "codex") {
    if (item.source.itemType !== "userMessage" || "codexReplyIds" in item.content) return null
  } else if (runtime === "opencode") {
    const projection = item.content.opencodeProjection
    if (item.source.itemType !== "message" || !item.source.clientMessageId || item.content.steering ||
      !projection || typeof projection !== "object" ||
      !("partial" in projection) || projection.partial !== false ||
      !("hidden" in projection) || projection.hidden !== false) return null
  } else return null

  const files = extractAttachments(item.content)
  const raw = item.content.attachments
  if (raw != null && (!Array.isArray(raw) || raw.length !== files.length ||
    files.some((file) => file.optimistic || !file.fileId.startsWith("file_")))) return null
  const original = messageText(item)
  const text = runtime === "codex" && files.length ? stripInjectedAttachmentMentions(original, item) : original
  return text.trim() || files.length ? { id: item.id, text, files, runtime } : null
}

type Target = NonNullable<ReturnType<typeof lastEditableMessage>>
type Action = { id: string; stop: boolean; start(): void }

export const LastMessageEditContext = React.createContext<Action | null>(null)

export function EditMessageButton({ itemId }: { itemId: string }) {
  const edit = React.useContext(LastMessageEditContext)
  const t = useTranslations("dashboard.session")
  if (edit?.id !== itemId) return null
  const label = t(edit.stop ? "editLastStop" : "editLast")
  return (
    <Button type="button" size="icon-sm" variant="ghost" className="text-muted-foreground"
      title={label} aria-label={label} onClick={edit.start}>
      <Pencil />
    </Button>
  )
}

type Options = {
  sessionId: string
  scope?: { runtimeId?: string | null; runtimeType?: string | null }
  items?: TimelineItem[]
  capabilities: ProtocolCapabilitySet | null
  status: string
  enabled: boolean
  execute(request: LastMessageEdit): Promise<boolean>
}

export function useLastMessageEdit({ sessionId, scope, items, capabilities, status, enabled, execute }: Options) {
  const t = useTranslations("dashboard.session")
  const [active, setActive] = React.useState<{ owner: string; target: Target } | null>(null)
  const owner = JSON.stringify([sessionId, scope?.runtimeType, scope?.runtimeId])
  const editing = active?.owner === owner ? active.target : null
  React.useEffect(() => {
    setActive((draft) => draft?.owner === owner ? draft : null)
  }, [owner])
  const target = React.useMemo(() => lastEditableMessage(items ?? [], sessionId, scope?.runtimeType ?? undefined),
    [items, sessionId, scope?.runtimeType])
  const send = findCapability(capabilities, CAPABILITY.sendMessage, scope)
  const supported = enabled && send?.supported && send.allowed && send.metadata &&
    typeof send.metadata === "object" && "editLastMessage" in send.metadata && send.metadata.editLastMessage === true &&
    (!send.runtimeId || send.runtimeId === scope?.runtimeId)
  const ready = Boolean(supported && send?.available && (status === "idle" || status === "error"))
  const stop = status === "running"
  const canStop = stop && supported && capabilityIsUsable(capabilities, CAPABILITY.interrupt, scope)
  const action: Action | null = !editing && target && (ready || canStop) ? {
    id: target.id, stop,
    async start() {
      if (stop) {
        try {
          if (!await execute({ action: "stop", targetItemId: target.id })) return
        } catch (err) {
          toast.error(err instanceof Error ? err.message : t("interruptFailed"))
          return
        }
      }
      setActive({ owner, target })
    },
  } : null
  const editor = editing ? (
    <LastMessageEditor key={owner} target={editing} stale={target?.id !== editing.id}
      waiting={stop || status === "stopping"} ready={ready}
      close={() => setActive(null)} execute={execute} />
  ) : null
  return { action, editor }
}

function LastMessageEditor({ target, stale, waiting, ready, close, execute }: {
  target: Target
  stale: boolean
  waiting: boolean
  ready: boolean
  close(): void
  execute: Options["execute"]
}) {
  const t = useTranslations("dashboard.session")
  const tNew = useTranslations("dashboard.new")
  const empty = tNew("attachmentOnlyPrompt")
  const [text, setText] = React.useState(target.files.length && target.text === empty ? "" : target.text)
  const [files, setFiles] = React.useState(target.files)
  const [sending, setSending] = React.useState(false)
  const [error, setError] = React.useState("")
  const attempt = React.useRef<{ input: string; id: string } | null>(null)
  const canSend = ready && !stale && !sending && Boolean(text.trim() || files.length)
  async function resend() {
    if (!canSend) return
    const content = text.trim() || (target.runtime === "codex" ? empty : "")
    const attachments = files.map(({ fileId }) => ({ fileId }))
    const input = JSON.stringify([content, attachments])
    if (attempt.current?.input !== input) attempt.current = { input, id: createClientId("msg") }
    setSending(true)
    setError("")
    try {
      const accepted = await execute({ action: "resend", targetItemId: target.id,
        content, attachments, clientMessageId: attempt.current.id })
      if (accepted) close()
    } catch (err) {
      setError(err instanceof Error && err.message ? err.message : t("editLastFailed"))
    } finally {
      setSending(false)
    }
  }
  return (
    <div className="px-4 pb-4 pt-2">
      <div className="mx-auto flex max-w-3xl flex-col gap-2 rounded-2xl border bg-card p-3 shadow-sm">
        <div className="flex flex-wrap items-center gap-x-2 gap-y-1">
          <span className="text-sm font-medium">{t("editLast")}</span>
          <span className="text-xs text-muted-foreground">{t("editLastHint")}</span>
        </div>
        {files.length > 0 && (
          <div className="flex flex-wrap gap-2">
            {files.map(({ fileId, name }, index) => (
              <Button key={fileId} type="button" variant="secondary" size="sm" className="max-w-full"
                disabled={sending} aria-label={t("editLastRemove", { name: name || fileId })}
                onClick={() => setFiles(files.filter((_, i) => i !== index))}>
                <span className="truncate">{name || fileId}</span><X />
              </Button>
            ))}
          </div>
        )}
        <Textarea autoFocus aria-label={t("editLast")} className="max-h-[30vh]" value={text}
          readOnly={sending} onChange={(event) => setText(event.currentTarget.value)}
          onKeyDown={(event) => {
            if (event.nativeEvent.isComposing || sending) return
            if (event.key === "Escape") close()
            if ((event.ctrlKey || event.metaKey) && event.key === "Enter") void resend()
          }} />
        {error && <p role="alert" className="text-sm text-destructive">{error}</p>}
        <div className="flex items-center justify-end gap-2">
          {!sending && (stale || !ready) && <span role="status" className="mr-auto text-xs text-muted-foreground">
            {t(stale ? "editLastStale" : waiting ? "editLastWait" : "editLastBlocked")}
          </span>}
          <Button type="button" variant="ghost" size="sm" disabled={sending} onClick={close}>{t("editLastCancel")}</Button>
          <Button type="button" size="sm" disabled={!canSend} onClick={resend}>{t("editLastSend")}</Button>
        </div>
      </div>
    </div>
  )
}
