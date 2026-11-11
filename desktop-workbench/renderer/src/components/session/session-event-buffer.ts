import type { ProtocolEventEnvelope, TimelineItem } from "@/features/dashboard/types"

export const SESSION_EVENT_FLUSH_MS = Math.ceil(1000 / 30)

function preservesOpenCodeLifecycle(event: ProtocolEventEnvelope, item: TimelineItem): boolean {
  // Keep even unmarked/malformed/conflicting facts: they can retire previews.
  // Session/item identity also covers updates which lose a source/projection.
  return event.sessionId.startsWith("opencode-") || item.id.startsWith("opencode-item-") ||
    item.source?.runtime === "opencode" || Boolean(item.content && Object.hasOwn(item.content, "opencodeProjection"))
}

/** Ordinary upserts contain complete items; OpenCode lifecycle facts are barriers. */
export function coalesceSessionEvents<T extends ProtocolEventEnvelope>(events: T[]): T[] {
  const result: T[] = []
  const items = new Map<string, T>()
  const drain = () => {
    result.push(...[...items.values()].sort((a, b) => a.sequence - b.sequence))
    items.clear()
  }
  for (const event of events) {
    const item = event.payload.item as TimelineItem | undefined
    if ((event.type === "timeline.item_created" || event.type === "timeline.item_updated") &&
        item && typeof item.id === "string" && typeof item.updatedSeq === "number" &&
        !preservesOpenCodeLifecycle(event, item)) {
      const key = JSON.stringify([event.sessionId, item.id])
      const previous = items.get(key)
      // Preserve anomalous older revisions for the existing sequence validator.
      if (previous && (previous.payload.item as TimelineItem).updatedSeq > item.updatedSeq) drain()
      items.set(key, event)
    } else {
      // Snapshots, lifecycle and interaction events are ordering barriers.
      drain()
      result.push(event)
    }
  }
  drain()
  return result
}

export function createSessionEventBuffer<T extends ProtocolEventEnvelope = ProtocolEventEnvelope>(commit: (events: T[]) => void) {
  let pending: T[] = []
  let timer: ReturnType<typeof setTimeout> | undefined
  let disposed = false
  const clear = () => {
    if (timer !== undefined) clearTimeout(timer)
    timer = undefined
    pending = []
  }
  const flush = () => {
    if (disposed || pending.length === 0) return
    const events = pending
    clear()
    commit(coalesceSessionEvents(events))
  }
  return {
    push(event: T) {
      if (disposed) return
      pending.push(event)
      // A fixed window, not debounce: continuous output cannot postpone a flush.
      timer ??= setTimeout(flush, SESSION_EVENT_FLUSH_MS)
    },
    // Authoritative reads are barriers: drop superseded events for a full
    // snapshot, or drain older events before applying a live capability read.
    clear,
    flush,
    dispose() {
      disposed = true
      clear()
    },
  }
}
