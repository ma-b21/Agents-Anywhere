/** Pure, bounded overlay lifecycle. No WS/UI wiring, timers, or publication.
 * One owner must create exactly one gate per physical WS, never for recovery.
 * Shape checks below are not crypto/source provenance or canonical freshness.
 */

export const OPENCODE_PREVIEW_TTL_MS = 30_000
export const OPENCODE_PREVIEW_MAX_SEEN = 64
export const OPENCODE_PREVIEW_MAX_ACTIVE_BYTES = 256 * 1024
const MAX_TEXT_BYTES = 64 * 1024
const MAX_CLOCK = Number.MAX_SAFE_INTEGER - OPENCODE_PREVIEW_TTL_MS
const ITEM_ID = /^opencode-item-[0-9a-f]{64}$/
const SESSION_ID = /^opencode-[0-9a-f]{64}$/
const GENERATION = /^[0-9a-f]{8}-[0-9a-f]{4}-4[0-9a-f]{3}-[89ab][0-9a-f]{3}-[0-9a-f]{12}$/

export type OpenCodePreviewScope = Readonly<{
  sessionId: string
  runtimeId: string
  sourceGeneration: string
}>

export type OpenCodePreviewOverlay = Readonly<{
  partId: string
  previewId: string
  keyVersion: number
  text: string
  expiresAt: number
}>

type Marker = { previewId: string; keyVersion: number; text: string; bytes: number }
type Seen = { maxVersion: number; retired: boolean; sequence: number }
type Active = OpenCodePreviewOverlay & { bytes: number }
type Item = Record<string, unknown> & { id: string; updatedSeq: number }

function record(value: unknown): value is Record<string, unknown> {
  return value !== null && typeof value === "object" && !Array.isArray(value)
}

function exactMatch(pattern: RegExp, value: string): boolean {
  // Require the entire identity, independent of regexp anchoring/flags.
  return pattern.exec(value)?.[0] === value
}

function sequence(value: unknown): value is number {
  return typeof value === "number" && Number.isSafeInteger(value) && value >= 0
}

function clock(value: number): boolean {
  return Number.isFinite(value) && value >= 0 && value <= MAX_CLOCK
}

// TextEncoder replaces isolated UTF-16 surrogates. Count strict UTF-8 instead,
// without allocating a second body or accepting a silently repaired string.
function textBytes(value: unknown): number | null {
  if (typeof value !== "string" || value.length > MAX_TEXT_BYTES) return null
  let bytes = 0
  for (let index = 0; index < value.length; index += 1) {
    const unit = value.charCodeAt(index)
    if (unit >= 0xd800 && unit <= 0xdbff) {
      const low = value.charCodeAt(index + 1)
      if (!(low >= 0xdc00 && low <= 0xdfff)) return null
      index += 1
      bytes += 4
    } else if (unit >= 0xdc00 && unit <= 0xdfff) return null
    else bytes += unit < 0x80 ? 1 : unit < 0x800 ? 2 : 3
    if (bytes > MAX_TEXT_BYTES) return null
  }
  return bytes
}

function marker(value: unknown): Marker | null {
  if (!record(value) || Object.keys(value).sort().join(",") !== "keyVersion,previewId,provisional,text,version" ||
      value.version !== 1 || value.provisional !== true ||
      typeof value.previewId !== "string" || !exactMatch(/^[A-Za-z0-9_-]{1,128}$/, value.previewId) ||
      !sequence(value.keyVersion) || value.keyVersion === 0) return null
  const bytes = textBytes(value.text)
  if (bytes === null) return null
  return { previewId: value.previewId, keyVersion: value.keyVersion, text: value.text as string, bytes }
}

export class OpenCodeLivePreviewGate {
  #scope: OpenCodePreviewScope
  #connection: object
  #closed = false
  #subscription: number | null = null
  #lastLiveSequence = 0
  #lastNow = 0
  #seen = new Map<string, Map<string, Seen>>()
  #seenCount = 0
  #active = new Map<string, Active>()
  #activeBytes = 0

  constructor(scope: OpenCodePreviewScope, connection: object) {
    this.#scope = { sessionId: "", runtimeId: "", sourceGeneration: "" }
    this.#connection = connection
    if (!record(scope) || typeof scope.sessionId !== "string" || !exactMatch(SESSION_ID, scope.sessionId) ||
        typeof scope.sourceGeneration !== "string" || !exactMatch(GENERATION, scope.sourceGeneration) ||
        typeof scope.runtimeId !== "string" || !scope.runtimeId || scope.runtimeId.length > 128 ||
        textBytes(scope.runtimeId) === null ||
        /[\x00-\x1f\x7f]/.test(scope.runtimeId) || !connection || typeof connection !== "object") {
      this.#disable()
      return
    }
    this.#scope = {
      sessionId: scope.sessionId,
      runtimeId: scope.runtimeId,
      sourceGeneration: scope.sourceGeneration,
    }
  }

  #disable(): void {
    this.#closed = true
    this.#active.clear()
    this.#activeBytes = 0
    this.#seen.clear()
    this.#seenCount = 0
  }

  #enter(connection: object, now: number): boolean {
    // Old/foreign callbacks cannot even advance the current gate's clock.
    if (connection !== this.#connection || this.#closed) return false
    if (!clock(now) || now < this.#lastNow) {
      this.#disable()
      return false
    }
    this.#lastNow = now
    for (const [partId, active] of this.#active) {
      if (active.expiresAt <= now) this.#removeActive(partId)
    }
    return true
  }

  #removeActive(partId: string): void {
    const old = this.#active.get(partId)
    if (old) this.#activeBytes -= old.bytes
    this.#active.delete(partId)
  }

  #partSequence(partId: string): number {
    let result = 0
    for (const seen of this.#seen.get(partId)?.values() ?? []) result = Math.max(result, seen.sequence)
    return result
  }

  #retire(partId: string, throughSequence: number): void {
    this.#removeActive(partId)
    for (const seen of this.#seen.get(partId)?.values() ?? []) {
      seen.retired = true
      seen.sequence = Math.max(seen.sequence, throughSequence)
    }
  }

  #remember(partId: string, value: Marker, seq: number): Seen | null {
    let part = this.#seen.get(partId)
    const old = part?.get(value.previewId)
    if (old) return old
    if (this.#seenCount >= OPENCODE_PREVIEW_MAX_SEEN) {
      this.#disable()
      return null
    }
    if (!part) {
      part = new Map()
      this.#seen.set(partId, part)
    }
    const seen = { maxVersion: 0, retired: false, sequence: seq }
    part.set(value.previewId, seen)
    this.#seenCount += 1
    return seen
  }

  #item(value: unknown): Item | null {
    if (!record(value) || value.sessionId !== this.#scope.sessionId ||
        typeof value.id !== "string" || !exactMatch(ITEM_ID, value.id) || !sequence(value.updatedSeq)) return null
    return value as Item
  }

  #marker(item: Item): Marker | null {
    const source = item.source
    const content = item.content
    const flags = record(content) ? content.opencodeProjection : null
    if (!record(source) || source.runtime !== "opencode" || source.runtimeId !== this.#scope.runtimeId ||
        (record(flags) && flags.sourceGeneration !== this.#scope.sourceGeneration)) {
      this.#disable()
      return null
    }
    if (!record(content) || !record(flags) || flags.version !== 1 || flags.hidden !== false || flags.partial !== false ||
        Object.keys(flags).sort().join(",") !== "hidden,livePreview,partial,sourceGeneration,version" ||
        item.role !== "assistant" ||
        !((source.itemType === "text" && item.type === "message" && content.kind === "markdown") ||
          (source.itemType === "reasoning" && item.type === "system" && content.kind === "reasoning"))) return null
    return marker(flags.livePreview)
  }

  subscribe(connection: object, highwater: number, now: number): void {
    if (!this.#enter(connection, now) || this.#subscription !== null) return
    if (!sequence(highwater)) { this.#disable(); return }
    this.#subscription = highwater
    this.#lastLiveSequence = highwater
  }

  observeLive(connection: object, event: unknown, preEventItemSequence: number, receivedAt: number, now: number, coldStart = false): void {
    if (!this.#enter(connection, now) || this.#subscription === null || !record(event) ||
        event.sessionId !== this.#scope.sessionId ||
        (event.type !== "timeline.item_created" && event.type !== "timeline.item_updated") ||
        !sequence(event.sequence) || !sequence(preEventItemSequence) || !record(event.payload)) return
    const item = this.#item(event.payload.item)
    if (!item || event.sequence !== item.updatedSeq || event.sequence <= this.#subscription ||
        event.sequence <= preEventItemSequence || event.sequence <= this.#lastLiveSequence ||
        event.sequence < this.#partSequence(item.id)) return
    if (!clock(receivedAt) || receivedAt > now) { this.#disable(); return }
    this.#lastLiveSequence = event.sequence
    this.#observe(item, true, receivedAt, now, coldStart)
  }

  observeSnapshot(connection: object, value: unknown, preMergeItemSequence: number, now: number): void {
    if (!this.#enter(connection, now) || !sequence(preMergeItemSequence)) return
    const item = this.#item(value)
    if (!item || item.updatedSeq < preMergeItemSequence || item.updatedSeq < this.#partSequence(item.id)) return
    this.#observe(item, false, now, now)
  }

  #observe(item: Item, live: boolean, receivedAt: number, now: number, coldStart = false): void {
    const value = this.#marker(item)
    if (this.#closed) return
    if (!value) { this.#retire(item.id, item.updatedSeq); return }
    const seen = this.#remember(item.id, value, item.updatedSeq)
    if (!seen || seen.retired) return
    // Integrated owners cannot regard a partial history read as a complete
    // inventory. Seed each unknown pair cold, without bypassing live watermarks.
    const firstIsCold = coldStart && seen.maxVersion === 0
    const newer = value.keyVersion > seen.maxVersion
    seen.sequence = Math.max(seen.sequence, item.updatedSeq)
    if (!newer) return // Duplicate/revision bumps cannot renew or revive.
    for (const [previewId, other] of this.#seen.get(item.id) ?? []) {
      if (previewId !== value.previewId) other.retired = true
    }
    seen.maxVersion = value.keyVersion
    this.#removeActive(item.id)
    // Even an expired/baseline observation consumes this version and retires
    // older IDs, so redelivery cannot restart its lifetime at a newer timestamp.
    const expiresAt = receivedAt + OPENCODE_PREVIEW_TTL_MS
    if (!live || firstIsCold || expiresAt <= now) return
    if (this.#activeBytes + value.bytes > OPENCODE_PREVIEW_MAX_ACTIVE_BYTES) {
      this.#disable()
      return
    }
    this.#active.set(item.id, {
      partId: item.id, previewId: value.previewId, keyVersion: value.keyVersion,
      text: value.text, expiresAt, bytes: value.bytes,
    })
    this.#activeBytes += value.bytes
  }

  retirePart(connection: object, partId: string, throughSequence: number, now: number): void {
    if (!this.#enter(connection, now) || typeof partId !== "string" || !exactMatch(ITEM_ID, partId) || !sequence(throughSequence) ||
        throughSequence < this.#partSequence(partId)) return
    this.#retire(partId, throughSequence)
  }

  close(connection: object): void {
    if (connection === this.#connection) this.#disable()
  }

  snapshot(connection: object, now: number): ReadonlyArray<OpenCodePreviewOverlay> {
    if (!this.#enter(connection, now)) return []
    return Object.freeze(Array.from(this.#active.values(), ({ partId, previewId, keyVersion, text, expiresAt }) =>
      Object.freeze({ partId, previewId, keyVersion, text, expiresAt })))
  }

  nextExpiry(connection: object, now: number): number | null {
    if (!this.#enter(connection, now) || !this.#active.size) return null
    let result = Infinity
    for (const active of this.#active.values()) result = Math.min(result, active.expiresAt)
    return result
  }

  stats(): Readonly<{ closed: boolean; seen: number; active: number; activeBytes: number }> {
    return { closed: this.#closed, seen: this.#seenCount, active: this.#active.size, activeBytes: this.#activeBytes }
  }
}
