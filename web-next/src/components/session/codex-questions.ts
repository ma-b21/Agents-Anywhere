import type { TimelineItem } from "@/features/dashboard/types"
import type { InputRequestDrafts, InputRequestQuestion } from "./input-request"

export type CodexQuestions = {
  questions: InputRequestQuestion[]
  replacesText: boolean
}

function nonBlank(value: unknown): value is string {
  return typeof value === "string" && value.trim().length > 0
}

function readQuestions(input: unknown): InputRequestQuestion[] {
  if (!Array.isArray(input)) return []
  const questions: InputRequestQuestion[] = []
  const seen = new Set<string>()
  for (const q of input) {
    if (!q || !nonBlank(q.id) || seen.has(q.id) || !nonBlank(q.title) ||
        !Array.isArray(q.options) || !q.options.every(nonBlank)) return []
    seen.add(q.id)
    questions.push({
      id: q.id, prompt: q.title, header: null, multiple: false, allowCustom: true,
      options: q.options.map((label: string, i: number) => ({ id: String(i), label, description: null })),
    })
  }
  return questions
}

// Only structured Codex messages participate. A regular list is just Markdown.
export function openCodexQuestions(items: TimelineItem[], sessionId: string) {
  const answered = new Set<string>()
  const candidates: TimelineItem[] = []
  const result = new Map<string, CodexQuestions>()
  for (const item of items) {
    if (item.sessionId !== sessionId || item.type !== "message" || item.source?.runtime !== "codex" ||
        item.status === "failed" || !item.content) continue
    if (item.role === "user" && Array.isArray(item.content.codexReplyIds)) {
      for (const id of item.content.codexReplyIds) if (nonBlank(id)) answered.add(id)
    } else if (item.role === "assistant" && Array.isArray(item.content.codexQuestions)) {
      candidates.push(item)
    }
  }
  for (const item of candidates) {
    const all = readQuestions(item.content.codexQuestions)
    const questions = all.filter((q) => !answered.has(q.id))
    if (!questions.length) continue
    const nativeText = all.map((q) =>
      [q.prompt, ...q.options.map((o) => `- ${o.label}`)].join("\n"),
    ).join("\n\n")
    result.set(item.id, {
      questions,
      replacesText: all.length === questions.length && nativeText === item.content.text,
    })
    for (const q of questions) answered.add(q.id)
  }
  return result
}

export function codexReply(questions: InputRequestQuestion[], drafts: InputRequestDrafts): string | null {
  if (!questions.length) return null
  const replies = []
  for (const q of questions) {
    const draft = drafts[q.id]
    if (!draft) return null
    const answer = draft.useCustom
      ? draft.customText.trim()
      : draft.optionIds.length === 1 ? q.options.find((o) => o.id === draft.optionIds[0])?.label : null
    if (!answer) return null
    replies.push({ questionItemId: q.id, question: q.prompt, answer })
  }
  return `<send_user_message_question_reply>\n${JSON.stringify(replies)}\n</send_user_message_question_reply>`
}

export function replyAccepted(reply: { ok?: boolean, result?: unknown }) {
  const result = reply.result
  if (!reply.ok) return false
  if (!result || typeof result !== "object") return true
  const operation = result as { ok?: unknown, error?: unknown, steered?: unknown }
  return operation.ok !== false && operation.steered !== false && operation.error == null
}

export type CodexReply = {
  clientMessageId: string
  action: "steer" | "send"
  content: string
}

type Draft = {
  fields: InputRequestDrafts
  attempt?: CodexReply
  busy?: boolean
  accepted?: string[]
}

const empty: Draft = { fields: {} }

// Owned by the signed-in view, memory only. Preserve failed intents across session
// changes, including when a delayed response arrives while the card is unmounted.
export class CodexDraftStore {
  private readonly entries = new Map<string, Draft>()
  private readonly listeners = new Set<() => void>()

  subscribe = (notify: () => void) => {
    this.listeners.add(notify)
    return () => { this.listeners.delete(notify) }
  }

  read(key: string): Draft {
    return this.entries.get(key) ?? empty
  }

  private save(key: string, draft: Draft) {
    this.entries.delete(key)
    this.entries.set(key, draft)
    if (this.entries.size > 64) {
      for (const [oldKey, oldDraft] of this.entries) {
        if (!oldDraft.busy) {
          this.entries.delete(oldKey)
          break
        }
      }
    }
    this.listeners.forEach((notify) => notify())
  }

  edit(key: string, question: InputRequestQuestion, field: InputRequestDrafts[string]) {
    const before = this.read(key)
    if (before.busy) return
    const id = JSON.stringify(question)
    const current = before.fields[id]
    const changed = current && codexReply([question], { [question.id]: current }) !==
      codexReply([question], { [question.id]: field })
    this.save(key, {
      ...before, attempt: changed ? undefined : before.attempt,
      fields: { ...before.fields, [id]: field },
    })
  }

  begin(key: string, attempt: CodexReply) {
    const before = this.read(key)
    if (before.busy || (before.attempt?.content === attempt.content && before.attempt.action !== attempt.action)) return false
    this.save(key, { ...before, attempt, busy: true })
    return true
  }

  finish(key: string, accepted: boolean, ids: string[]) {
    const before = this.read(key)
    this.save(key, accepted
      ? { fields: {}, accepted: [...(before.accepted ?? []), ...ids] }
      : { ...before, busy: false })
  }
}

export function codexDraftFor(draft: Draft, form: CodexQuestions) {
  const questions = form.questions.filter((q) => !draft.accepted?.includes(q.id))
  const drafts: InputRequestDrafts = Object.fromEntries(questions.map((q) => [
    q.id, draft.fields[JSON.stringify(q)] ?? { optionIds: [], customText: "", useCustom: false },
  ]))
  const content = codexReply(questions, drafts)
  return { questions, drafts, content, retry: draft.attempt?.content === content ? draft.attempt : null }
}
