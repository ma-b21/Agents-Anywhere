"use client"

import * as React from "react"
import { useTranslations } from "next-intl"
import { Button } from "@/components/ui/button"
import { createClientId } from "@/lib/id"
import { codexDraftFor, type CodexDraftStore, type CodexQuestions, type CodexReply } from "./codex-questions"
import { InputRequestFields } from "./session-approval-card"
import type { SessionMessageAction } from "./session-message-action"

export const CodexReplyContext = React.createContext<{
  action: SessionMessageAction | null
  sending: boolean
  submit: (request: CodexReply) => Promise<boolean>
} | null>(null)

export function CodexQuestionCard({ form, store, draftKey, children }: {
  form: CodexQuestions
  store: CodexDraftStore
  draftKey: string
  children: React.ReactNode
}) {
  const t = useTranslations("dashboard.session")
  const common = useTranslations("common")
  const fieldId = React.useId()
  const channel = React.useContext(CodexReplyContext)
  const draft = React.useSyncExternalStore(store.subscribe, () => store.read(draftKey), () => store.read(draftKey))
  const { questions, drafts, content, retry } = codexDraftFor(draft, form)
  if (!channel || !questions.length) return children
  const { action, sending, submit } = channel
  const stale = retry !== null && action !== null && action !== retry.action
  const send = async () => {
    if (sending || !action || !content || stale) return
    const request = retry ?? { action, content, clientMessageId: createClientId("msg") }
    if (!store.begin(draftKey, request)) return
    let ok = false
    try {
      ok = await submit(request)
    } finally {
      store.finish(draftKey, ok, questions.map((q) => q.id))
    }
  }
  return (
    <>
      {(!form.replacesText || questions.length !== form.questions.length) && children}
      <div className="flex min-w-0 flex-col gap-3 rounded-xl border bg-card p-4">
        <InputRequestFields
          noticeId={fieldId}
          form={{ questions }}
          drafts={drafts}
          otherLabel={t("inputRequestOther")}
          disabled={sending || !!draft.busy}
          onDraftChange={(id, field) => {
            const question = questions.find((q) => q.id === id)
            if (question) store.edit(draftKey, question, field)
          }}
        />
        {stale && <p className="text-sm text-muted-foreground" role="status">{t("messageActionUnavailable")}</p>}
        <Button type="button" size="sm" className="self-end" disabled={sending || draft.busy || !action || !content || stale} onClick={send}>
          {retry ? common("retry") : action === "steer" ? t("steer") : t("inputRequestSubmit")}
        </Button>
      </div>
    </>
  )
}
