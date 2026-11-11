import assert from "node:assert/strict"
import test from "node:test"
import { registerSource } from "./helpers/onboarding-source.mjs"

const loader = registerSource()
const { OpenCodePreviewOwner, prepareOpenCodePreviewObservations: prepare } = await import("../src/components/session/opencode-preview-owner.ts")
const { OpenCodeLivePreviewGate } = await import("../src/components/session/opencode-live-preview.ts")
const { mergeTimelineItems, mergeTimelineSnapshot } = await import("../src/components/session/optimistic-timeline.ts")
loader.deregister()

const SESSION = `opencode-${"a".repeat(64)}`
const PART = `opencode-item-${"b".repeat(64)}`
const GENERATION = "f17ffbfa-c04c-49fd-bf4e-136a76d6feb1"
const session = { id: SESSION, runtime: "opencode", runtimeId: "fixture" }
const item = (seq, version = seq, previewId = "A") => ({
  id: PART, sessionId: SESSION, updatedSeq: seq, revision: seq, orderSeq: 1, contentHash: `hash-${seq}`,
  type: "message", role: "assistant", status: "running",
  source: { runtime: "opencode", runtimeId: "fixture", itemType: "text" },
  content: { kind: "markdown", text: "canonical", opencodeProjection: {
    version: 1, hidden: false, partial: false, sourceGeneration: GENERATION,
    ...(previewId === null ? {} : { livePreview: { version: 1, provisional: true, previewId, keyVersion: version, text: `private-${seq}` } }),
  } },
})
const event = (value, connection, receivedAt) => ({
  sessionId: SESSION, type: "timeline.item_updated", sequence: value.updatedSeq,
  payload: { item: value }, receipt: { kind: "live", connection, receivedAt },
})
function setup() {
  const connection = {}
  const owner = new OpenCodePreviewOwner(SESSION, connection)
  owner.subscribe(10, 1)
  let items = []
  return {
    owner, connection,
    live(value, receivedAt = value.updatedSeq, now = receivedAt, sender = connection) {
      const next = mergeTimelineItems(items, [value])
      const view = owner.advance(session, prepare(items, next, [value], { event: event(value, sender, receivedAt) }), now)
      items = next
      return view
    },
    cold(value, now = value.updatedSeq) {
      const next = mergeTimelineItems(items, [value])
      const view = owner.advance(session, prepare(items, next, [value]), now)
      items = next
      return view
    },
    items: () => items,
  }
}

test("integrated owner seeds every unknown pair cold then admits only a higher live version", () => {
  const h = setup()
  assert.equal(h.live(item(11, 900)), null)
  assert.equal(h.live(item(12, 900)), null)
  assert.equal(h.live(item(13, 901)).overlays[0].text, "private-13")
  assert.equal(h.live(item(14, 99999, "B")), null)
  assert.equal(h.live(item(15, 100000, "B")).overlays[0].previewId, "B")
  assert.equal(h.live(item(16, 902, "A")).overlays[0].previewId, "B", "late retired ID cannot replace B")
})

test("cold REST seeds but never activates, and repeated versions do not renew TTL", () => {
  const h = setup()
  assert.equal(h.cold(item(11)), null)
  const live = h.live(item(12), 12, 100)
  assert.equal(live.overlays[0].expiresAt, 30012)
  assert.equal(h.owner.nextExpiry(), 30012)
  assert.equal(h.cold(item(13, 12), 200), live)
  assert.equal(h.owner.sweep(30011), live)
  assert.equal(h.owner.sweep(30012), null)
  assert.equal(h.owner.nextExpiry(), null)
  assert.equal(h.live(item(14, 12), 30013), null)
})

test("lifecycle retirement persists across unmarked, malformed and changed-ID observations", () => {
  for (const kind of ["unmarked", "malformed", "replacement"]) {
    const h = setup()
    h.live(item(11)); h.live(item(12))
    const middle = item(13, 1, kind === "replacement" ? "B" : null)
    if (kind === "malformed") middle.content.opencodeProjection = ["not-a-record"]
    assert.equal(h.live(middle), null)
    assert.equal(h.live(item(14, 100)), null, kind)
  }
})

test("foreign physical receipts cannot bind, seed, retire or renew the current owner", () => {
  const h = setup()
  assert.equal(h.live(item(11), 11, 11, {}), null)
  assert.equal(h.live(item(12)), null, "foreign A was not seeded")
  const view = h.live(item(13))
  assert.equal(h.live(item(14, 1, null), 14, 14, {}), view)
  assert.equal(h.live(item(15, 13)), view, "a duplicate version does not renew")
})

test("scope locks once; generation or runtime conflicts permanently close rather than rebind", () => {
  for (const change of ["generation", "runtime", "runtime-id", "session"]) {
    const h = setup()
    h.live(item(11)); h.live(item(12))
    const next = item(13)
    const target = { ...session }
    if (change === "generation") next.content.opencodeProjection.sourceGeneration = "c6fbc64b-6391-49f5-aebe-d2e1bec4295a"
    if (change === "runtime") target.runtime = "codex"
    if (change === "runtime-id") target.runtimeId = "other"
    if (change === "session") target.id = "other"
    h.owner.advance(target, [{ item: next, before: 12, event: event(next, h.connection, 13) }], 13)
    assert.equal(h.owner.closed(), true, change)
    assert.equal(h.live(item(14)), null)
    h.owner.subscribe(0, 14)
    assert.equal(h.owner.closed(), true)
  }
})

test("malformed first marker cannot lock a scope; strict canonical text and identity remain untouched", () => {
  const h = setup()
  const malformed = item(11)
  malformed.content.opencodeProjection.livePreview.version = 2
  h.live(malformed)
  const valid = item(12)
  Object.freeze(valid.content.opencodeProjection.livePreview)
  assert.equal(h.live(valid), null)
  assert.equal(h.live(item(13)).scope.sourceGeneration, GENERATION)
  assert.equal(valid.content.opencodeProjection.livePreview.text, "private-12")
  assert.equal(JSON.stringify(h.items()).includes("private-"), false)
  assert.equal(h.items()[0].contentHash, "hash-13")
})

test("invalid or backwards clocks fail closed before binding and after activation", () => {
  for (const now of [NaN, Infinity, -1, Number.MAX_SAFE_INTEGER, 0]) {
    const h = setup()
    h.owner.advance(session, [], now)
    assert.equal(h.owner.closed(), true, String(now))
    assert.equal(h.live(item(11)), null)
  }
  const h = setup()
  h.live(item(11)); h.live(item(12))
  assert.equal(h.owner.sweep(11), null)
  assert.equal(h.owner.closed(), true)
})

test("subscription is first-only and invalid subscription closes an unbound owner", () => {
  const h = setup()
  h.owner.subscribe(999, 2)
  h.live(item(11))
  assert.ok(h.live(item(12)))
  for (const sequence of [-1, NaN, 1.1, Number.MAX_SAFE_INTEGER + 1]) {
    const owner = new OpenCodePreviewOwner(SESSION, {})
    owner.subscribe(sequence, 0)
    assert.equal(owner.closed(), true)
  }
})

test("live highwater consumes cold first observations; stale calls cannot seed unseen pairs", () => {
  const connection = {}
  const gate = new OpenCodeLivePreviewGate({ sessionId: SESSION, runtimeId: "fixture", sourceGeneration: GENERATION }, connection)
  gate.subscribe(connection, 10, 0)
  gate.observeLive(connection, event(item(20, 1), connection, 1), 0, 1, 1, true)
  gate.observeLive(connection, event(item(19, 99, "B"), connection, 2), 0, 2, 2, true)
  assert.equal(gate.stats().seen, 1)
  gate.observeLive(connection, event(item(21, 100, "B"), connection, 3), 20, 3, 3, true)
  assert.equal(gate.snapshot(connection, 3).length, 0)
  gate.observeLive(connection, event(item(22, 101, "B"), connection, 4), 21, 4, 4, true)
  assert.equal(gate.snapshot(connection, 4)[0].previewId, "B")
})

test("older same-sequence loser cannot retire or seed a preview; new incoming tie wins", () => {
  const h = setup()
  h.live(item(11)); const view = h.live(item(12))
  const old = item(12, 1, null)
  const olderMerge = mergeTimelineItems([old], h.items())
  const olderObservations = prepare(h.items(), olderMerge, [old], { older: true })
  assert.equal(olderObservations.length, 0)
  assert.equal(h.owner.advance(session, olderObservations, 13), view)
  const incomingMerge = mergeTimelineItems(h.items(), [old])
  const incomingObservations = prepare(h.items(), incomingMerge, [old])
  assert.equal(incomingObservations.length, 1)
  assert.equal(h.owner.advance(session, incomingObservations, 14), null)
  assert.equal(h.live(item(15, 99)), null)
})

test("duplicate snapshot IDs observe only actual last highest-sequence raw winner", () => {
  const before = [item(12)]
  const loser = item(13, 1, null)
  const winner = item(13, 2, "B")
  const stale = item(11, 999, "C")
  const incoming = [loser, winner, stale]
  const after = mergeTimelineItems(before, incoming)
  const observations = prepare(before, after, incoming)
  assert.equal(observations.length, 1)
  assert.equal(observations[0].item, winner)
  assert.equal(observations[0].before, 12)
  assert.deepEqual(prepare(before, mergeTimelineItems(incoming, before), incoming, { older: true }), [])
  const current = [item(11)]
  const last = item(12, 99, null)
  const older = [winner, last]
  assert.equal(prepare(current, mergeTimelineItems(older, current), older, { older: true })[0].item, last)
})

test("snapshot retires only actual removals at the permitted watermark, not absence alone", () => {
  const h = setup()
  h.live(item(11)); const view = h.live(item(12))
  const partial = mergeTimelineSnapshot(h.items(), 12, [], 11)
  const none = prepare(h.items(), partial.items, [], { removalWatermark: 11 })
  assert.equal(none.length, 0)
  assert.equal(h.owner.advance(session, none, 13), view)
  const complete = mergeTimelineSnapshot(h.items(), 12, [], 12)
  const removed = prepare(h.items(), complete.items, [], { removalWatermark: 12 })
  assert.deepEqual(removed, [{ removed: PART, through: 12 }])
  assert.equal(h.owner.advance(session, removed, 14), null)
  assert.equal(h.live(item(15, 999)), null)
})

test("64-pair budget is permanent per connection and cached accessors do not sweep or allocate", () => {
  const h = setup()
  for (let index = 0; index < 64; index++) h.live(item(11 + index, 1, `id-${index}`))
  assert.equal(h.owner.closed(), false)
  h.live(item(75, 2, "id-63"))
  const view = h.owner.view()
  for (let index = 0; index < 1000; index++) {
    assert.equal(h.owner.view(), view)
    assert.equal(h.owner.nextExpiry(), 30075)
  }
  h.live(item(76, 1, "overflow"))
  assert.equal(h.owner.closed(), true)
  assert.equal(h.owner.view(), null)
  assert.equal(h.owner.nextExpiry(), null)
})
