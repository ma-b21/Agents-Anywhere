import type { SessionView, TimelineItem } from "@/features/dashboard/types"
import { sessionRuntimeId, sessionRuntimeType } from "@/features/dashboard/runtime-instances"
import type { ReceivedSessionEvent } from "./session-event-state"
import {
  OpenCodeLivePreviewGate,
  OPENCODE_PREVIEW_TTL_MS,
  type OpenCodePreviewOverlay,
  type OpenCodePreviewScope,
} from "./opencode-live-preview"

export type OpenCodePreviewView = Readonly<{
  scope: OpenCodePreviewScope
  overlays: ReadonlyArray<OpenCodePreviewOverlay>
}>

export type OpenCodePreviewObservation =
  | { item: TimelineItem; before: number; event?: ReceivedSessionEvent }
  | { removed: string; through: number }

/** Prepare only after the actual pure merge, never mutate the gate here.
 * Equal-sequence older items lose to current, unlike incoming upserts/snapshots.
 * Incoming snapshots fold highest sequence; the older merge's initial map
 * instead keeps the last raw duplicate before merging current items.
 */
export function prepareOpenCodePreviewObservations(
  before: readonly TimelineItem[],
  after: readonly TimelineItem[],
  incoming: readonly TimelineItem[],
  options: { older?: boolean; event?: ReceivedSessionEvent; removalWatermark?: number } = {},
): OpenCodePreviewObservation[] {
  const previous = new Map(before.map(item => [item.id, item]))
  const winners = new Map(after.map(item => [item.id, item]))
  const candidates = new Map<string, TimelineItem>()
  for (const item of incoming) {
    const old = candidates.get(item.id)
    if (options.older || !old || item.updatedSeq >= old.updatedSeq) candidates.set(item.id, item)
  }
  const result: OpenCodePreviewObservation[] = []
  for (const item of candidates.values()) {
    const old = previous.get(item.id)
    if (winners.get(item.id)?.updatedSeq !== item.updatedSeq ||
        (old && (options.older ? item.updatedSeq <= old.updatedSeq : item.updatedSeq < old.updatedSeq))) continue
    result.push({ item, before: old?.updatedSeq ?? 0, event: options.event })
  }
  if (options.removalWatermark !== undefined) {
    for (const item of before) {
      if (!winners.has(item.id) && item.updatedSeq <= options.removalWatermark) {
        result.push({ removed: item.id, through: options.removalWatermark })
      }
    }
  }
  return result
}

function record(value: unknown): value is Record<string, unknown> {
  return value !== null && typeof value === "object" && !Array.isArray(value)
}

/** One physical socket; never rebind or reset even after close/overflow.
 * Owns no timer, listener, raw body history or second seen/admission table.
 */
export class OpenCodePreviewOwner {
  #connection: object
  #sessionId: string
  #closed = false
  #gate: OpenCodeLivePreviewGate | null = null
  #scope: OpenCodePreviewScope | null = null
  #subscription: { sequence: number; now: number } | null = null
  #view: OpenCodePreviewView | null = null
  #nextExpiry: number | null = null
  #lastNow = 0

  constructor(sessionId: string, connection: object) {
    this.#sessionId = sessionId
    this.#connection = connection
  }

  // Cached reads only. These must remain safe inside render/getSnapshot.
  view(): OpenCodePreviewView | null { return this.#view }
  nextExpiry(): number | null { return this.#nextExpiry }
  closed(): boolean { return this.#closed }

  subscribe(sequence: number, now: number): void {
    if (this.#closed || this.#subscription || !this.#enter(now)) return
    if (!Number.isSafeInteger(sequence) || sequence < 0) { this.close(); return }
    this.#subscription = { sequence, now }
    this.#gate?.subscribe(this.#connection, sequence, now)
    this.#refresh(now)
  }

  advance(session: SessionView, observations: readonly OpenCodePreviewObservation[], now: number): OpenCodePreviewView | null {
    if (this.#closed || !this.#enter(now)) return null
    if (session.id !== this.#sessionId || sessionRuntimeType(session) !== "opencode" ||
        (this.#scope && this.#scope.runtimeId !== sessionRuntimeId(session))) {
      this.close()
      return null
    }
    try {
      for (const observation of observations) {
        if ("removed" in observation) {
          // retirePart does not create an unknown-part tombstone.
          this.#gate?.retirePart(this.#connection, observation.removed, observation.through, now)
          continue
        }
        const { item, before, event } = observation
        if (event && event.receipt.kind === "live" && event.receipt.connection !== this.#connection) continue
        if (!this.#gate) {
          // Lock only from a strict, accepted raw marker, using the gate's own
          // validation rather than a second looser copy of the marker codec.
          if (event?.receipt.kind === "live" && (!this.#subscription ||
              event.sequence !== item.updatedSeq || event.sequence <= before ||
              event.sequence <= this.#subscription.sequence)) continue
          const flags = record(item.content) ? item.content.opencodeProjection : null
          if (!record(flags) || typeof flags.sourceGeneration !== "string") continue
          const scope = Object.freeze({
            sessionId: this.#sessionId,
            runtimeId: sessionRuntimeId(session),
            sourceGeneration: flags.sourceGeneration,
          })
          const candidate = new OpenCodeLivePreviewGate(scope, this.#connection)
          candidate.observeSnapshot(this.#connection, item, before, now)
          if (candidate.stats().closed || candidate.stats().seen !== 1) continue
          this.#scope = scope
          this.#gate = candidate
          if (this.#subscription) candidate.subscribe(this.#connection, this.#subscription.sequence, now)
        }
        if (this.#scope?.runtimeId !== sessionRuntimeId(session)) { this.close(); break }
        if (event?.receipt.kind === "live") {
          this.#gate.observeLive(this.#connection, event, before, event.receipt.receivedAt, now, true)
        } else {
          this.#gate.observeSnapshot(this.#connection, item, before, now)
        }
      }
      this.#refresh(now)
    } catch {
      // Gate failures never undo a successfully computed canonical merge.
      this.close()
    }
    return this.#view
  }

  sweep(now: number): OpenCodePreviewView | null {
    if (!this.#closed && this.#enter(now)) {
      try { this.#refresh(now) } catch { this.close() }
    }
    return this.#view
  }

  close(): void {
    this.#gate?.close(this.#connection)
    this.#closed = true
    this.#view = null
    this.#nextExpiry = null
  }

  #enter(now: number): boolean {
    if (!Number.isFinite(now) || now < this.#lastNow || now < 0 ||
        now > Number.MAX_SAFE_INTEGER - OPENCODE_PREVIEW_TTL_MS) {
      this.close()
      return false
    }
    this.#lastNow = now
    return true
  }

  #refresh(now: number): void {
    if (!this.#gate || this.#closed) return
    const overlays = this.#gate.snapshot(this.#connection, now)
    this.#nextExpiry = this.#gate.nextExpiry(this.#connection, now)
    if (this.#gate.stats().closed) { this.close(); return }
    if (overlays.length === 0) { this.#view = null; return }
    const previous = this.#view?.overlays
    if (previous?.length === overlays.length && previous.every((old, index) => {
      const next = overlays[index]
      return next && old.partId === next.partId && old.previewId === next.previewId &&
        old.keyVersion === next.keyVersion && old.text === next.text && old.expiresAt === next.expiresAt
    })) return
    this.#view = Object.freeze({ scope: this.#scope!, overlays })
  }
}
