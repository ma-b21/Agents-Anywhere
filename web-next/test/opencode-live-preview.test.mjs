import assert from "node:assert/strict"
import test from "node:test"
import {
  OpenCodeLivePreviewGate,
  OPENCODE_PREVIEW_TTL_MS as TTL,
} from "../src/components/session/opencode-live-preview.ts"

const SCOPE = {
  sessionId: `opencode-${"a".repeat(64)}`,
  runtimeId: "rti_fixture",
  sourceGeneration: "c6fbc64b-6391-49f5-aebe-d2e1bec4295a",
}

function item(seq, { part = 1, id = "A", version = 1, text = "provisional", kind = "text", preview = true } = {}) {
  return {
    id: `opencode-item-${part.toString(16).padStart(64, "0")}`,
    sessionId: SCOPE.sessionId,
    type: kind === "text" ? "message" : "system",
    role: "assistant",
    status: "running",
    updatedSeq: seq,
    source: { runtime: "opencode", runtimeId: SCOPE.runtimeId, itemType: kind },
    content: {
      kind: kind === "text" ? "markdown" : "reasoning",
      text: "unchanged canonical",
      opencodeProjection: {
        version: 1, sourceGeneration: SCOPE.sourceGeneration, hidden: false, partial: false,
        ...(preview ? { livePreview: { version: 1, provisional: true, previewId: id, keyVersion: version, text } } : {}),
      },
    },
  }
}

function event(value) {
  return { type: "timeline.item_updated", sessionId: SCOPE.sessionId, sequence: value.updatedSeq, payload: { item: value } }
}

function setup(highwater = 10) {
  const ws = {}
  const gate = new OpenCodeLivePreviewGate(SCOPE, ws)
  gate.subscribe(ws, highwater, 0)
  return { ws, gate }
}

function live(gate, ws, seq, options = {}, { before = seq - 1, received = 0, now = received } = {}) {
  const value = item(seq, options)
  const original = structuredClone(value)
  gate.observeLive(ws, event(value), before, received, now)
  assert.deepEqual(value, original)
  return value
}

for (const scope of [
  null, undefined, [], {}, { ...SCOPE, sessionId: null },
  { ...SCOPE, sessionId: { toString: () => SCOPE.sessionId } },
  { ...SCOPE, sourceGeneration: { toString: () => SCOPE.sourceGeneration } },
  { ...SCOPE, runtimeId: "\ud800" }, { ...SCOPE, runtimeId: "\udfff" },
  { ...SCOPE, runtimeId: "" }, { ...SCOPE, runtimeId: "a".repeat(129) },
  { ...SCOPE, runtimeId: "a\nb" }, { ...SCOPE, sourceGeneration: "bad" },
]) {
  test(`invalid scope shape is terminal (${typeof scope})`, () => {
    const ws = {}
    const gate = new OpenCodeLivePreviewGate(scope, ws)
    gate.subscribe(ws, 10, 0)
    live(gate, ws, 11)
    assert.deepEqual(gate.stats(), { closed: true, seen: 0, active: 0, activeBytes: 0 })
  })
}

test("scope validation does not coerce identity objects or retain their mutable reference", () => {
  let calls = 0
  const value = { toString: () => { calls += 1; return SCOPE.sessionId } }
  const ws = {}
  const gate = new OpenCodeLivePreviewGate({ ...SCOPE, sessionId: value }, ws)
  assert.equal(calls, 0)
  value.toString = () => "changed"
  assert.equal(gate.stats().closed, true)
})

test("retire does not coerce non-string part identities", () => {
  const { ws, gate } = setup()
  live(gate, ws, 11)
  let calls = 0
  const partId = { toString: () => { calls += 1; return item(0).id } }
  gate.retirePart(ws, partId, 99, 0)
  assert.equal(calls, 0)
  assert.equal(gate.snapshot(ws, 0).length, 1)
})

for (const suffix of ["\n", "\r", "\r\n", "\u2028", "\u2029"]) {
  test(`identity and marker matches reject trailing terminator ${JSON.stringify(suffix)}`, () => {
    for (const field of ["sessionId", "sourceGeneration"]) {
      const { ws } = setup()
      const gate = new OpenCodeLivePreviewGate({ ...SCOPE, [field]: SCOPE[field] + suffix }, ws)
      assert.equal(gate.stats().closed, true)
    }
    const { ws, gate } = setup()
    live(gate, ws, 11, { id: "A" + suffix })
    assert.equal(gate.stats().seen, 0)
    const value = item(12)
    value.id += suffix
    gate.observeLive(ws, event(value), 11, 0, 0)
    assert.equal(gate.stats().seen, 0)
    live(gate, ws, 13)
    gate.retirePart(ws, item(0).id + suffix, 99, 0)
    assert.equal(gate.snapshot(ws, 0).length, 1)
  })
}

for (const kind of ["text", "reasoning"]) {
  test(`${kind}: new live marker is separate from immutable canonical and expires exactly`, () => {
    const { ws, gate } = setup()
    live(gate, ws, 11, { kind }, { received: 100 })
    const overlay = gate.snapshot(ws, 100)
    assert.deepEqual(overlay, [{ partId: item(0).id, previewId: "A", keyVersion: 1, text: "provisional", expiresAt: 30100 }])
    assert.equal(gate.nextExpiry(ws, 100), 30100)
    assert.throws(() => { overlay[0].text = "changed" }, TypeError)
    assert.throws(() => { overlay.push({}) }, TypeError)
    assert.notEqual(gate.snapshot(ws, 100), overlay)
    assert.equal(gate.snapshot(ws, 30099).length, 1)
    assert.deepEqual(gate.snapshot(ws, 30100), [])
    assert.equal(gate.nextExpiry(ws, 30100), null)
    assert.deepEqual(gate.stats(), { closed: false, seen: 1, active: 0, activeBytes: 0 })
  })
}

test("before subscription live cannot activate, second subscribed cannot reset or raise highwater", () => {
  const ws = {}
  const gate = new OpenCodeLivePreviewGate(SCOPE, ws)
  live(gate, ws, 11)
  assert.deepEqual(gate.snapshot(ws, 0), [])
  gate.subscribe(ws, 10, 0)
  gate.subscribe(ws, 999, 0)
  live(gate, ws, 11)
  assert.equal(gate.snapshot(ws, 0).length, 1)
  gate.close(ws)
  gate.subscribe(ws, 0, 0)
  live(gate, ws, 12, { version: 2 })
  assert.deepEqual(gate.snapshot(ws, 0), [])
})

for (const mutate of [
  (entry) => { entry.sequence = 10 },
  (entry) => { entry.sequence = 12 },
  (entry) => { entry.type = "timeline.snapshot" },
  (entry) => { entry.type = "session.meta.updated" },
  (entry) => { entry.sessionId = "foreign" },
  (entry) => { entry.payload.item.sessionId = "foreign" },
  (entry) => { entry.payload.item.updatedSeq = true },
  (entry) => { entry.payload.item.id = "bad" },
]) {
  test(`invalid or non-live event ignored: ${mutate}`, () => {
    const { ws, gate } = setup()
    const entry = event(item(11))
    mutate(entry)
    gate.observeLive(ws, entry, 10, 0, 0)
    assert.deepEqual(gate.snapshot(ws, 0), [])
  })
}

test("strict pre-event item sequence cannot equal or exceed the new sequence", () => {
  for (const pre of [11, 12, -1, true, NaN, Infinity, undefined]) {
    const { ws, gate } = setup()
    gate.observeLive(ws, event(item(11)), pre, 0, 0)
    assert.deepEqual(gate.snapshot(ws, 0), [])
  }
})

test("global live highwater conservatively rejects a late different part", () => {
  const { ws, gate } = setup()
  live(gate, ws, 15, { part: 1 })
  live(gate, ws, 14, { part: 2 })
  live(gate, ws, 15, { part: 2 })
  assert.equal(gate.snapshot(ws, 0).length, 1)
  live(gate, ws, 16, { part: 2 })
  assert.equal(gate.snapshot(ws, 0).length, 2)
})

test("duplicates and higher revisions do not renew; higher key version may renew after TTL", () => {
  const { ws, gate } = setup()
  live(gate, ws, 11)
  live(gate, ws, 12, {}, { received: 20000 })
  assert.equal(gate.nextExpiry(ws, 20000), TTL)
  assert.deepEqual(gate.snapshot(ws, TTL), [])
  live(gate, ws, 13, {}, { received: TTL + 1 })
  assert.deepEqual(gate.snapshot(ws, TTL + 1), [])
  live(gate, ws, 14, { version: 2, text: "new" }, { received: TTL + 2 })
  assert.equal(gate.nextExpiry(ws, TTL + 2), 2 * TTL + 2)
  live(gate, ws, 15, { version: 1 }, { received: TTL + 3 })
  assert.equal(gate.snapshot(ws, TTL + 3)[0].text, "new")
})

test("buffered new events use receive time, not drain time or previous processing clock", () => {
  const { ws, gate } = setup()
  gate.snapshot(ws, 20000)
  live(gate, ws, 11, {}, { received: 100, now: 25000 })
  assert.equal(gate.nextExpiry(ws, 25000), 30100)
  assert.equal(gate.stats().closed, false)
  assert.deepEqual(gate.snapshot(ws, 30100), [])
})

test("already expired buffered event consumes version and retires old generation", () => {
  const { ws, gate } = setup()
  live(gate, ws, 11, { id: "A" })
  live(gate, ws, 12, { id: "B" }, { received: 0, now: TTL })
  assert.deepEqual(gate.snapshot(ws, TTL), [])
  live(gate, ws, 13, { id: "B" }, { received: TTL + 1 })
  live(gate, ws, 14, { id: "A", version: 99 }, { received: TTL + 2 })
  assert.deepEqual(gate.snapshot(ws, TTL + 2), [])
  live(gate, ws, 15, { id: "B", version: 2 }, { received: TTL + 3 })
  assert.equal(gate.snapshot(ws, TTL + 3)[0].previewId, "B")
})

test("A -> B -> late A never retires or replaces B, even for a larger A version", () => {
  const { ws, gate } = setup()
  live(gate, ws, 11)
  live(gate, ws, 12, { id: "B" })
  live(gate, ws, 13, { id: "A", version: 99 })
  assert.equal(gate.snapshot(ws, 0)[0].previewId, "B")
  live(gate, ws, 14, { id: "B", version: 2 })
  assert.equal(gate.snapshot(ws, 0)[0].keyVersion, 2)
})

test("all cold/recovery snapshot versions are seen but never activate", () => {
  const { ws, gate } = setup()
  gate.observeSnapshot(ws, item(11), 10, 0)
  live(gate, ws, 12)
  assert.deepEqual(gate.snapshot(ws, 0), [])
  live(gate, ws, 13, { version: 2 })
  assert.equal(gate.snapshot(ws, 0).length, 1)
  gate.observeSnapshot(ws, item(14, { version: 3 }), 13, 0)
  assert.deepEqual(gate.snapshot(ws, 0), [])
  live(gate, ws, 15, { version: 3 })
  assert.deepEqual(gate.snapshot(ws, 0), [])
  live(gate, ws, 16, { version: 4 })
  assert.equal(gate.snapshot(ws, 0)[0].keyVersion, 4)
})

test("snapshot before subscribed also blocks the cold version; same version cannot renew active TTL", () => {
  const ws = {}
  const gate = new OpenCodeLivePreviewGate(SCOPE, ws)
  gate.observeSnapshot(ws, item(11), 0, 0)
  gate.subscribe(ws, 10, 0)
  live(gate, ws, 12)
  assert.deepEqual(gate.snapshot(ws, 0), [])
  live(gate, ws, 13, { version: 2 })
  gate.observeSnapshot(ws, item(14, { version: 2 }), 13, 20000)
  assert.equal(gate.nextExpiry(ws, 20000), TTL)
})

for (const path of ["live", "snapshot", "retire"]) {
  test(`${path}: accepted no-marker/explicit lifecycle retires and cannot resurrect`, () => {
    const { ws, gate } = setup()
    live(gate, ws, 11)
    if (path === "live") live(gate, ws, 12, { preview: false })
    if (path === "snapshot") gate.observeSnapshot(ws, item(12, { preview: false }), 11, 0)
    if (path === "retire") gate.retirePart(ws, item(0).id, 11, 0)
    live(gate, ws, 13, { version: 99 })
    assert.deepEqual(gate.snapshot(ws, 0), [])
    live(gate, ws, 14, { id: "B" })
    assert.equal(gate.snapshot(ws, 0)[0].previewId, "B")
  })
}

test("stale REST/snapshot/retire cannot clear or roll back a newer live preview", () => {
  const { ws, gate } = setup()
  live(gate, ws, 15)
  gate.observeSnapshot(ws, item(14, { preview: false }), 15, 0)
  gate.observeSnapshot(ws, item(14, { preview: false }), 0, 0)
  gate.retirePart(ws, item(0).id, 14, 0)
  assert.equal(gate.snapshot(ws, 0).length, 1)
})

test("retirement sequence is retained only on already-seen part records", () => {
  for (const explicit of [true, false]) {
    const { ws, gate } = setup()
    live(gate, ws, 11)
    if (explicit) gate.retirePart(ws, item(0).id, 100, 0)
    else gate.observeSnapshot(ws, item(100, { preview: false }), 11, 0)
    gate.observeSnapshot(ws, item(99, { id: "old" }), 0, 0)
    assert.equal(gate.stats().seen, 1)
    live(gate, ws, 101, { id: "new" })
    assert.equal(gate.snapshot(ws, 0)[0].previewId, "new")
  }
})

for (const changes of [{ type: "tool" }, { role: "tool" }, { type: "system" }, { role: null }]) {
  test(`non-text canonical shape ${JSON.stringify(changes)} cannot display`, () => {
    const { ws, gate } = setup()
    const value = Object.assign(item(11), changes)
    gate.observeLive(ws, event(value), 10, 0, 0)
    assert.deepEqual(gate.snapshot(ws, 0), [])
  })
}

test("ordinary status done does not infer relative freshness or ended", () => {
  const { ws, gate } = setup()
  const value = { ...item(11), status: "done" }
  gate.observeLive(ws, event(value), 10, 0, 0)
  assert.equal(gate.snapshot(ws, 0).length, 1)
  gate.retirePart(ws, value.id, 11, 0)
  assert.deepEqual(gate.snapshot(ws, 0), [])
})

test("old physical WS cannot touch clock, seen, close, subscription or successor display", () => {
  const { ws, gate } = setup()
  const old = {}
  live(gate, ws, 11)
  gate.subscribe(old, -1, NaN)
  gate.observeLive(old, event(item(999)), 0, Infinity, Infinity)
  gate.observeSnapshot(old, item(999, { preview: false }), 0, NaN)
  gate.retirePart(old, item(0).id, 999, NaN)
  gate.close(old)
  assert.deepEqual(gate.snapshot(old, NaN), [])
  assert.equal(gate.nextExpiry(old, NaN), null)
  assert.deepEqual(gate.stats(), { closed: false, seen: 1, active: 1, activeBytes: 11 })
  assert.equal(gate.snapshot(ws, 0).length, 1)
})

test("close is terminal; a new connection needs its own subscription and new gate", () => {
  const { ws, gate } = setup()
  live(gate, ws, 11)
  gate.close(ws)
  assert.deepEqual(gate.stats(), { closed: true, seen: 0, active: 0, activeBytes: 0 })
  gate.subscribe(ws, 0, 0)
  live(gate, ws, 12, { version: 2 })
  assert.deepEqual(gate.snapshot(ws, 0), [])
  const newer = {}
  const next = new OpenCodeLivePreviewGate(SCOPE, newer)
  next.subscribe(newer, 12, 0)
  live(next, newer, 13)
  gate.close(ws)
  assert.equal(next.snapshot(newer, 0).length, 1)
})

for (const now of [-1, NaN, Infinity, Number.MAX_SAFE_INTEGER - TTL + 1]) {
  test(`invalid monotonic time ${now} closes and releases`, () => {
    const { ws, gate } = setup()
    live(gate, ws, 11)
    gate.snapshot(ws, now)
    assert.deepEqual(gate.stats(), { closed: true, seen: 0, active: 0, activeBytes: 0 })
  })
}

test("processing time rollback or receivedAt in the future closes", () => {
  for (const received of [-1, NaN, Infinity, 101]) {
    const { ws, gate } = setup()
    live(gate, ws, 11, {}, { received, now: 100 })
    assert.equal(gate.stats().closed, true)
  }
  const { ws, gate } = setup()
  live(gate, ws, 11, {}, { received: 100 })
  gate.snapshot(ws, 99)
  assert.equal(gate.stats().closed, true)
})

test("fractional monotonic time and maximum safe deadline work", () => {
  const { ws, gate } = setup()
  const now = Number.MAX_SAFE_INTEGER - TTL
  live(gate, ws, 11, {}, { received: now })
  assert.equal(gate.nextExpiry(ws, now), Number.MAX_SAFE_INTEGER)
  const another = setup()
  live(another.gate, another.ws, 11, {}, { received: 0.5 })
  assert.equal(another.gate.nextExpiry(another.ws, 0.5), TTL + 0.5)
})

for (const text of ["", "中文", "🙂汉字\n\t\x00\"\\", "a".repeat(65536), "🙂".repeat(16384)]) {
  test(`strict UTF8 accepts full body with ${text.length} UTF16 units`, () => {
    const { ws, gate } = setup()
    live(gate, ws, 11, { text })
    assert.equal(gate.snapshot(ws, 0)[0].text, text)
    assert.equal(gate.stats().activeBytes, Buffer.byteLength(text))
  })
}

for (const text of [null, true, 1, [], {}, "\ud800", "\udfff", "a".repeat(65537), "🙂".repeat(16385)]) {
  test(`invalid strict UTF8 body is refused (${typeof text}, ${text?.length})`, () => {
    const { ws, gate } = setup()
    live(gate, ws, 11)
    live(gate, ws, 12, { version: 2, text })
    assert.deepEqual(gate.snapshot(ws, 0), [])
    live(gate, ws, 13, { version: 3 })
    assert.deepEqual(gate.snapshot(ws, 0), [])
  })
}

for (const changes of [
  { version: 2 }, { provisional: false }, { provisional: 1 }, { previewId: "bad id" },
  { previewId: "a".repeat(129) }, { previewId: "中文" }, { keyVersion: true },
  { keyVersion: 0 }, { keyVersion: 1.1 }, { keyVersion: Number.MAX_SAFE_INTEGER + 1 }, { extra: "x" },
]) {
  test(`invalid marker schema ${JSON.stringify(changes)} is not shown`, () => {
    const { ws, gate } = setup()
    const value = item(11)
    Object.assign(value.content.opencodeProjection.livePreview, changes)
    gate.observeLive(ws, event(value), 10, 0, 0)
    assert.deepEqual(gate.snapshot(ws, 0), [])
  })
}

for (const changes of [{ hidden: true }, { partial: true }, { hidden: 0 }, { partial: 0 }, { gap: "oversized_item" }]) {
  test(`hidden/partial/invalid flag ${JSON.stringify(changes)} retires`, () => {
    const { ws, gate } = setup()
    live(gate, ws, 11)
    const value = item(12)
    Object.assign(value.content.opencodeProjection, changes)
    gate.observeSnapshot(ws, value, 11, 0)
    live(gate, ws, 13, { version: 99 })
    assert.deepEqual(gate.snapshot(ws, 0), [])
  })
}

test("scope changes close; stale scope snapshots cannot close current gate", () => {
  for (const section of ["runtime", "runtimeId", "sourceGeneration"]) {
    const { ws, gate } = setup()
    live(gate, ws, 12)
    const value = item(11)
    if (section === "sourceGeneration") value.content.opencodeProjection[section] = "foreign"
    else value.source[section] = "foreign"
    gate.observeSnapshot(ws, value, 12, 0)
    assert.equal(gate.stats().closed, false)
    value.updatedSeq = 13
    gate.observeSnapshot(ws, value, 12, 0)
    assert.equal(gate.stats().closed, true)
  }
})

test("seen includes 64 expired/snapshot/retired IDs; 65th closes instead of evicting", () => {
  const { ws, gate } = setup(0)
  for (let index = 1; index <= 64; index += 1) {
    const value = item(index, { id: `gen_${index}` })
    if (index % 2) gate.observeSnapshot(ws, value, 0, 0)
    else live(gate, ws, index, { id: `gen_${index}` })
  }
  gate.snapshot(ws, TTL)
  assert.equal(gate.stats().seen, 64)
  live(gate, ws, 65, { id: "overflow" }, { received: TTL })
  assert.deepEqual(gate.stats(), { closed: true, seen: 0, active: 0, activeBytes: 0 })
  gate.subscribe(ws, 0, TTL)
  live(gate, ws, 66, { id: "gen_1", version: 99 }, { received: TTL })
  assert.deepEqual(gate.snapshot(ws, TTL), [])
})

test("aggregate 256KiB exact body budget, replacement net bytes and overflow release", () => {
  const { ws, gate } = setup(0)
  for (let part = 1; part <= 4; part += 1) live(gate, ws, part, { part, text: "🙂".repeat(16384) })
  assert.equal(gate.stats().activeBytes, 256 * 1024)
  live(gate, ws, 5, { part: 1, version: 2, text: "a".repeat(65536) })
  assert.equal(gate.stats().activeBytes, 256 * 1024)
  assert.equal(gate.stats().closed, false)
  live(gate, ws, 6, { part: 5, text: "x" })
  assert.deepEqual(gate.stats(), { closed: true, seen: 0, active: 0, activeBytes: 0 })
})

test("expired bodies are swept before aggregate admission; empty display counts zero bytes", () => {
  const { ws, gate } = setup(0)
  for (let part = 1; part <= 4; part += 1) live(gate, ws, part, { part, text: "a".repeat(65536) })
  live(gate, ws, 5, { part: 5, text: "x" }, { received: TTL })
  live(gate, ws, 6, { part: 6, text: "" }, { received: TTL })
  assert.deepEqual(gate.stats(), { closed: false, seen: 6, active: 2, activeBytes: 1 })
})

test("arbitrary unmarked parts never create a tombstone/part-sequence registry", () => {
  const { ws, gate } = setup(0)
  for (let part = 1; part <= 5000; part += 1) {
    live(gate, ws, part, { part, preview: false })
    gate.retirePart(ws, item(0, { part }).id, part, 0)
  }
  assert.deepEqual(gate.stats(), { closed: false, seen: 0, active: 0, activeBytes: 0 })
})

test("source/marker inputs are never retained as mutable objects", () => {
  const scope = { ...SCOPE }
  const ws = {}
  const gate = new OpenCodeLivePreviewGate(scope, ws)
  scope.runtimeId = "changed"
  gate.subscribe(ws, 10, 0)
  const value = item(11)
  gate.observeLive(ws, event(value), 10, 0, 0)
  value.content.opencodeProjection.livePreview.text = "changed"
  value.content.opencodeProjection.livePreview.previewId = "changed"
  assert.equal(gate.snapshot(ws, 0)[0].text, "provisional")
  assert.equal(gate.snapshot(ws, 0)[0].previewId, "A")
})
