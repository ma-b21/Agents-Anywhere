import assert from "node:assert/strict"
import test from "node:test"
import { coalesceSessionEvents, createSessionEventBuffer, SESSION_EVENT_FLUSH_MS, sessionEventBufferHasRoom } from "../src/components/session/session-event-buffer.ts"

test("recovery buffer independently enforces raw byte and event limits", () => {
  assert.equal(sessionEventBufferHasRoom(Array(127).fill(1), 1), true)
  assert.equal(sessionEventBufferHasRoom(Array(128).fill(1), 1), false)
  assert.equal(sessionEventBufferHasRoom([8 * 1024 * 1024], 1), false)
  assert.equal(sessionEventBufferHasRoom([], 8 * 1024 * 1024), true)
})

test("an oversized recovery event commits synchronously without entering the pending queue", () => {
  const batches = []
  const buffer = createSessionEventBuffer(events => batches.push(events))
  const oversized = event(2)
  oversized.payload.item.content.text = "x".repeat(8 * 1024 * 1024)
  buffer.push(event(1))
  buffer.push(oversized)
  assert.deepEqual(batches.map(batch => batch.map(value => value.sequence)), [[1], [2]])
  buffer.flush()
  assert.equal(batches.length, 2)
  buffer.push(event(3))
  buffer.flush()
  assert.equal(batches.at(-1)[0].sequence, 3)
  buffer.dispose()
})

test("synchronous event flood flushes bounded batches without discarding lifecycle", () => {
  const batches = []
  const buffer = createSessionEventBuffer(events => batches.push(events))
  for (let seq = 1; seq <= 1000; seq++) buffer.push(event(seq, "part", "opencode-session"))
  buffer.flush()
  assert.equal(batches.flat().length, 1000)
  assert.ok(batches.every(batch => batch.length <= 128))
  buffer.dispose()
})
import { OpenCodeLivePreviewGate } from "../src/components/session/opencode-live-preview.ts"

function event(sequence, id = "message", sessionId = "session") {
  return { eventId: `event-${sequence}`, sessionId, sequence, cursor: `seq:${sequence}`,
    type: sequence === 1 ? "timeline.item_created" : "timeline.item_updated",
    payload: { item: { id, sessionId, updatedSeq: sequence, content: { text: String(sequence) } } } }
}

test("1000 incoming revisions per second commit at most 30 batches and flush the final text", t => {
  t.mock.timers.enable({ apis: ["setTimeout", "Date"], now: 0 })
  const commits = []
  const buffer = createSessionEventBuffer(events => commits.push({ at: Date.now(), events }))
  for (let sequence = 1; sequence <= 1000; sequence++) {
    buffer.push(event(sequence))
    t.mock.timers.tick(1)
  }
  assert.ok(commits.length > 20 && commits.length <= 30)
  t.mock.timers.tick(SESSION_EVENT_FLUSH_MS)
  assert.equal(commits.at(-1).events.at(-1).payload.item.content.text, "1000")
  for (let index = 1; index < commits.length; index++) {
    assert.ok(commits[index].at - commits[index - 1].at >= SESSION_EVENT_FLUSH_MS)
  }
  assert.ok(commits.every(commit => commit.events.length === 1))
  buffer.dispose()
})

test("snapshots and lifecycle events preserve barriers between coalesced item revisions", () => {
  const snapshot = { sequence: 3, type: "timeline.snapshot", sessionId: "session", payload: { items: [] } }
  const ended = { sequence: 6, type: "runtime.state.updated", sessionId: "session", payload: { state: { status: "idle" } } }
  const events = coalesceSessionEvents([event(1), event(2), snapshot, event(4, "next"), event(5, "next"), ended])
  assert.deepEqual(events.map(event => event.sequence), [2, 3, 5, 6])
  assert.equal(events[1], snapshot)
  assert.equal(events.at(-1), ended)
})

test("different items and sessions retain their latest contents and sequence order", () => {
  const events = coalesceSessionEvents([event(1, "a"), event(2, "b"), event(3, "a"), event(4, "a", "other")])
  assert.deepEqual(events.map(event => [event.sessionId, event.payload.item.id, event.sequence]), [
    ["session", "b", 2], ["session", "a", 3], ["other", "a", 4],
  ])
})

test("an older item revision cannot discard a newer revision already buffered", () => {
  const older = event(2)
  older.payload.item.updatedSeq = 0
  assert.deepEqual(coalesceSessionEvents([event(1), older]).map(event => event.payload.item.updatedSeq), [1, 0])
})

test("changing sessions cancels the old timer and never commits stale queued events", t => {
  t.mock.timers.enable({ apis: ["setTimeout"] })
  const commits = []
  const buffer = createSessionEventBuffer(events => commits.push(events))
  buffer.push(event(1))
  buffer.dispose()
  buffer.push(event(2))
  t.mock.timers.tick(1000)
  assert.deepEqual(commits, [])
})

test("an authoritative snapshot discards superseded queued events without losing subsequent output", t => {
  t.mock.timers.enable({ apis: ["setTimeout"] })
  const commits = []
  const buffer = createSessionEventBuffer(events => commits.push(events))
  buffer.push(event(10))
  buffer.clear()
  buffer.push(event(2)) // A replaced snapshot may restart the sequence.
  t.mock.timers.tick(SESSION_EVENT_FLUSH_MS)
  assert.deepEqual(commits.flat().map(event => event.sequence), [2])
  buffer.dispose()
})

test("a live-read barrier drains older projections once before the authoritative result", t => {
  t.mock.timers.enable({ apis: ["setTimeout"] })
  const order = []
  const buffer = createSessionEventBuffer(events => order.push(...events.map(event => event.sequence)))
  buffer.push(event(1))
  buffer.push(event(2))
  buffer.flush()
  order.push("live-read")
  buffer.push(event(3))
  t.mock.timers.tick(SESSION_EVENT_FLUSH_MS)
  assert.deepEqual(order, [2, "live-read", 3])
  buffer.dispose()
})

for (const hint of ["session", "item", "source", "projection"]) {
  test(`OpenCode ${hint} identity preserves unmarked and malformed upserts as barriers`, () => {
    const changes = [event(2), event(3), event(4)]
    for (const value of changes) {
      if (hint === "session") value.sessionId = "opencode-fixture"
      if (hint === "item") value.payload.item.id = "opencode-item-fixture"
      if (hint === "source") value.payload.item.source = { runtime: "opencode" }
      if (hint === "projection") value.payload.item.content.opencodeProjection = null
    }
    const merged = coalesceSessionEvents([event(1), ...changes, event(5), event(6)])
    assert.deepEqual(merged.map(value => value.sequence), [1, 2, 3, 4, 6])
    for (const [index, value] of changes.entries()) assert.equal(merged[index + 1], value)
  })
}

test("OpenCode retains every lifecycle fact while still publishing at most 30 batches per second", t => {
  t.mock.timers.enable({ apis: ["setTimeout", "Date"], now: 0 })
  const commits = []
  const received = []
  const connection = {}
  const buffer = createSessionEventBuffer(events => commits.push(events))
  for (let sequence = 1; sequence <= 1000; sequence++) {
    const value = { ...event(sequence, "opencode-item-fixture"), receipt: Object.freeze({ kind: "live", connection, receivedAt: Date.now() }) }
    received.push(value)
    buffer.push(value)
    t.mock.timers.tick(1)
  }
  t.mock.timers.tick(SESSION_EVENT_FLUSH_MS)
  assert.ok(commits.length > 20 && commits.length <= 30)
  const committed = commits.flat()
  assert.equal(committed.length, 1000)
  for (const [index, value] of received.entries()) {
    assert.equal(committed[index], value)
    assert.equal(committed[index].receipt, value.receipt)
    assert.equal(value.receipt.receivedAt, index)
  }
  buffer.dispose()
})

const scope = { sessionId: `opencode-${"a".repeat(64)}`, runtimeId: "fixture", sourceGeneration: "c6fbc64b-6391-49f5-aebe-d2e1bec4295a" }
function previewEvent(sequence, previewId, version = 1) {
  const value = event(sequence, `opencode-item-${"b".repeat(64)}`, scope.sessionId)
  Object.assign(value.payload.item, {
    type: "message", role: "assistant", status: "running",
    source: { runtime: "opencode", runtimeId: scope.runtimeId, itemType: "text" },
    content: { kind: "markdown", text: "canonical", opencodeProjection: {
      version: 1, sourceGeneration: scope.sourceGeneration, hidden: false, partial: false,
      ...(previewId ? { livePreview: { version: 1, provisional: true, previewId, keyVersion: version, text: previewId } } : {}),
    } },
  })
  return value
}
for (const scenario of ["unmarked", "replacement"]) {
  test(`actual gate cannot revive retired A after coalescing ${scenario} lifecycle facts`, () => {
    const ws = {}
    const gate = new OpenCodeLivePreviewGate(scope, ws)
    gate.subscribe(ws, 0, 0)
    gate.observeLive(ws, previewEvent(1, "A"), 0, 0, 0)
    const batch = scenario === "unmarked" ? [previewEvent(2, null), previewEvent(3, "A", 2)] : [previewEvent(2, "B"), previewEvent(3, "A", 99)]
    const retained = coalesceSessionEvents(batch)
    let preSequence = 1
    for (const value of retained) {
      gate.observeLive(ws, value, preSequence, 1, 1)
      preSequence = value.sequence
    }
    assert.deepEqual(gate.snapshot(ws, 1).map(value => value.previewId), scenario === "unmarked" ? [] : ["B"])
  })
}
