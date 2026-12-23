import assert from "node:assert/strict"
import { readFileSync } from "node:fs"
import test from "node:test"
import ts from "typescript"
import { registerSource } from "./helpers/onboarding-source.mjs"

const loader = registerSource()
const eventState = await import("../src/components/session/session-event-state.ts")
const { createSessionEventBuffer, SESSION_EVENT_FLUSH_MS, sessionEventBufferHasRoom } = await import("../src/components/session/session-event-buffer.ts")
const { createSessionRemoteStore } = await import("../src/components/session/session-remote-store.ts")
const { mergeTimelineItems, mergeTimelineSnapshot } = await import("../src/components/session/optimistic-timeline.ts")
const { nextTimelineResetVersion } = await import("../src/components/session/session-review-history.ts")
const { OpenCodePreviewOwner, prepareOpenCodePreviewObservations } = await import("../src/components/session/opencode-preview-owner.ts")
const { sessionRuntimeType } = await import("../src/features/dashboard/runtime-instances.ts")
const { OPENCODE_PREVIEW_TTL_MS } = await import("../src/components/session/opencode-live-preview.ts")
loader.deregister()

// Execute the actual complete WS effect and production parse/reducers. Only
// its external transport/clock/timer boundary is simulated; no network or UI.
const source = readFileSync(new URL("../src/components/session-detail.tsx", import.meta.url), "utf8")
const ast = ts.createSourceFile("session-detail.tsx", source, ts.ScriptTarget.Latest, true, ts.ScriptKind.TSX)
const helperNames = [
  "sessionStateFromSnapshot", "mergeSessionSnapshot", "mergeSessionEvent", "readPayloadValue", "isTimelineItem", "isNotice",
  "mergeNotices", "catalogUpdateFromEvent", "catalogsSemanticallyEqual", "sessionSemanticallyEqual", "runtimeStatesSemanticallyEqual",
  "parseProtocolEvent", "cursorSequence", "sessionEventCanUpdateState",
]
const helperDeclarations = new Map()
const effects = []
function containsSocket(node) {
  if (ts.isNewExpression(node) && node.expression.getText(ast) === "WebSocket") return true
  return ts.forEachChild(node, containsSocket) === true
}
function visit(node) {
  if (ts.isFunctionDeclaration(node) && helperNames.includes(node.name?.text)) helperDeclarations.set(node.name.text, node.getText(ast))
  if (ts.isCallExpression(node) && node.expression.getText(ast) === "React.useEffect" && containsSocket(node.arguments[0])) effects.push(node.arguments[0])
  ts.forEachChild(node, visit)
}
visit(ast)
assert.equal(effects.length, 1, "exactly one actual WS effect")
for (const name of helperNames) assert.ok(helperDeclarations.has(name), `actual helper exists: ${name}`)
function evaluate(code, bindings, result) {
  const { outputText } = ts.transpileModule(code, { compilerOptions: { target: ts.ScriptTarget.ES2022, module: ts.ModuleKind.ESNext } })
  return new Function(...Object.keys(bindings), `${outputText}; return ${result};`)(...Object.values(bindings))
}
const helpers = evaluate([...helperDeclarations.values()].join("\n"), {
  ...eventState, mergeTimelineItems, mergeTimelineSnapshot, nextTimelineResetVersion,
  console: { info() {} },
}, `{ ${helperNames.join(",")} }`)

const SESSION = `opencode-${"a".repeat(64)}`
const GENERATION = "c6fbc64b-6391-49f5-aebe-d2e1bec4295a"
const pump = async () => { for (let index = 0; index < 24; index++) await Promise.resolve() }
function deferred() {
  let resolve, reject
  const promise = new Promise((ok, fail) => { resolve = ok; reject = fail })
  return { promise, resolve, reject }
}
function item(sequence, { sessionId = SESSION, preview = "A", keyVersion = sequence, runtime = "opencode", id = `opencode-item-${"b".repeat(64)}` } = {}) {
  return {
    id, sessionId, type: "message", status: "running", role: "assistant", orderSeq: 1,
    updatedSeq: sequence, revision: sequence, contentHash: `hash-${sequence}`,
    source: { runtime, runtimeId: "fixture", itemType: "text" },
    content: { kind: "markdown", text: `canonical-${sequence}`,
      ...(runtime === "opencode" ? { opencodeProjection: {
        version: 1, sourceGeneration: GENERATION, hidden: false, partial: false,
        ...(preview === null ? {} : { livePreview: { version: 1, provisional: true, previewId: preview, keyVersion, text: `private-${keyVersion}` } }),
      } } : {}),
    },
    createdAt: "fixture", updatedAt: "fixture", completedAt: null,
  }
}
function event(sequence, type = "timeline.item_updated", payload, sessionId = SESSION) {
  return {
    protocolVersion: "1.0", eventId: `${type}-${sequence}`, sequence, cursor: `seq:${sequence}`, type, sessionId, emittedAt: "fixture",
    payload: payload ?? { item: item(sequence, { sessionId }) },
  }
}
function session(sessionId = SESSION, sequence = 10, status = "offline", runtime = "opencode") {
  return { id: sessionId, runtime, runtimeId: "fixture", updatedSeq: sequence, connectorStatus: status, takeover: true }
}
function snapshot(sessionId = SESSION, sequence = 10, items = [], runtime = "opencode") {
  return helpers.sessionStateFromSnapshot({
    session: session(sessionId, sequence, "offline", runtime), state: null, timeline: { items, nextSeq: sequence, hasMore: false },
    notices: [], catalogs: {}, effectiveCapabilities: null, eventCursor: `seq:${sequence}`, serverTime: "snapshot",
  })
}
const recovery = (events = [], sequence = 10) => ({ events, nextCursor: `seq:${sequence}`, snapshotRequired: false })
const capabilitySet = allowed => ({ capabilities: [{ capabilityId: "session.send_message", version: "1", supported: true, available: true, allowed }] })

function eventTarget(extra = {}) {
  const listeners = new Map()
  return {
    ...extra, listeners,
    addEventListener(type, callback) {
      if (!listeners.has(type)) listeners.set(type, new Set())
      listeners.get(type).add(callback)
    },
    removeEventListener(type, callback) { listeners.get(type)?.delete(callback) },
    emit(type) { for (const callback of [...(listeners.get(type) ?? [])]) callback() },
  }
}

function setup(t, { sessionId = SESSION, runtime = "opencode", parseDelay = 0, visibility = "visible" } = {}) {
  t.mock.timers.enable({ apis: ["setTimeout"] })
  const store = createSessionRemoteStore(null)
  const calls = { tickets: [], loads: [], recoveries: [], capabilities: [], timers: [], parsed: [], order: [], batches: [], pushed: [], resolved: [], errors: [], loading: [], sessions: [], publications: [], merges: [], cursorReads: 0 }
  store.subscribe(() => calls.publications.push(store.getSnapshot()))
  const sockets = []
  const clock = { now: 0 }
  const stream = { current: false }
  const previewLifecycleRef = { current: null }
  const fault = { mergeSequence: null }
  const document = eventTarget({ visibilityState: visibility })
  const window = eventTarget({
    setTimeout: (callback, delay) => {
      const id = setTimeout(callback, delay)
      calls.timers.push({ id, callback, delay })
      return id
    },
    clearTimeout: id => clearTimeout(id),
  })
  const cursor = new eventState.SessionEventSequenceCursor(sessionId, 0)
  const originalCurrent = cursor.current.bind(cursor)
  cursor.current = key => { calls.cursorReads++; return originalCurrent(key) }
  class MockSocket {
    constructor(url) { this.url = url; this.closed = false; sockets.push(this) }
    open() { this.onopen?.({}) }
    message(value) { this.onmessage?.({ data: typeof value === "string" ? value : JSON.stringify(value) }) }
    close() { this.closed = true; this.onclose?.({}) }
  }
  const apiPromise = (name, args) => {
    const pending = deferred()
    calls[name].push({ ...pending, args })
    return pending.promise
  }
  let nextId = 0
  const bindings = {
    ...eventState, ...helpers, nextTimelineResetVersion, sessionEventBufferHasRoom,
    OpenCodePreviewOwner, prepareOpenCodePreviewObservations, sessionRuntimeType, previewLifecycleRef,
    mergeSessionEvent: (current, incoming) => {
      calls.merges.push(incoming)
      if (incoming.sequence === fault.mergeSequence) throw new Error("fixture pure merge failure")
      return helpers.mergeSessionEvent(current, incoming)
    },
    isLocalOptimisticSession: false, sessionId, token: "fixture-token", eventSequenceCursor: cursor,
    createSessionEventBuffer: commit => {
      const buffer = createSessionEventBuffer(events => { calls.batches.push(events); commit(events) })
      return { ...buffer, push: received => { calls.pushed.push(received); buffer.push(received) } }
    },
    setState: store.update,
    clearResolvedOptimisticMessagesRef: { current: (...args) => calls.resolved.push(args) },
    applyOptimisticItemsRef: { current: value => value },
    onSessionUpdatedRef: { current: value => calls.sessions.push(value) },
    loadInitialSessionState: (...args) => apiPromise("loads", args),
    dashboardApi: {
      createWsTicket: (...args) => apiPromise("tickets", args),
      getSessionEvents: (...args) => apiPromise("recoveries", args),
      getSessionRuntimeCapabilities: (...args) => apiPromise("capabilities", args),
      sessionWebSocketUrl: (id, ticket) => `ws://fixture.invalid/${id}/${ticket}`,
    },
    createClientId: () => `fixture-${++nextId}`, WebSocket: MockSocket,
    performance: { now: () => { calls.order.push(["clock", clock.now]); return clock.now } },
    parseProtocolEvent: data => {
      calls.order.push(["parse", clock.now])
      clock.now += parseDelay
      const parsed = helpers.parseProtocolEvent(data)
      calls.parsed.push(parsed)
      return parsed
    },
    window, document,
    recoverOpenCodeRef: { current: null }, streamConnectedRef: stream, tSessionRef: { current: key => key },
    setError: value => calls.errors.push(value), setLoading: value => calls.loading.push(value),
  }
  const cleanup = evaluate(`const effect = ${effects[0].getText(ast)};`, bindings, "effect()")
  t.after(cleanup)
  return {
    calls, sockets, store, clock, stream, cursor, cleanup, document, window, previewLifecycleRef, fault,
    async connect(index = 0) { calls.tickets[index].resolve({ ticket: `ticket-${index}` }); await pump(); return sockets.at(-1) },
    async load(sequence = 10, items = [], index = 0) {
      calls.loads[index].resolve({ canonical: snapshot(sessionId, sequence, items, runtime), rawItems: items })
      await pump()
    },
    tick: () => t.mock.timers.tick(SESSION_EVENT_FLUSH_MS),
    events: () => calls.batches.flat(),
    send(socket, value, receivedAt) { if (receivedAt !== undefined) clock.now = receivedAt; socket.message(value) },
  }
}

test("actual onmessage timestamps before parse and preserves initial-buffer lifecycle facts", async t => {
  const h = setup(t, { parseDelay: 100 })
  const ws = await h.connect()
  for (const [sequence, preview, receivedAt] of [[11, "A", 1], [12, null, 2], [13, "A", 3]]) {
    const wire = event(sequence, "timeline.item_updated", { item: item(sequence, { preview }) })
    wire.receipt = { kind: "recovery", receivedAt: -1 }
    h.send(ws, wire, receivedAt)
  }
  assert.deepEqual(h.calls.order, [["clock", 1], ["parse", 1], ["clock", 2], ["parse", 2], ["clock", 3], ["parse", 3]])
  assert.equal(h.calls.pushed.length, 0)
  h.clock.now = 10000
  await h.load()
  h.tick()
  const events = h.events()
  assert.deepEqual(events.map(value => value.sequence), [11, 12, 13])
  assert.deepEqual(events.map(value => value.receipt.receivedAt), [1, 2, 3])
  for (const [index, value] of events.entries()) {
    assert.equal(value, h.calls.pushed[index])
    assert.equal(value.payload, h.calls.parsed[index].payload)
    assert.equal(value.receipt.kind, "live")
    assert.equal(value.receipt.connection, ws)
    assert.equal(Object.isFrozen(value.receipt), true)
  }
  const canonical = JSON.stringify(h.store.getSnapshot())
  assert.equal(canonical.includes("livePreview"), false)
  assert.equal(canonical.includes("receipt"), false)
  assert.equal(h.store.getSnapshot().items[0].content.text, "canonical-13")
})

test("REST recovery explicitly replaces forged live receipt and queued live data retains its own clock", async t => {
  const h = setup(t)
  const ws = await h.connect()
  await h.load()
  h.send(ws, event(10, "session.subscribed", {}), 10)
  const wire = event(11)
  wire.receipt = { kind: "live", connection: ws, receivedAt: 99999 }
  h.send(ws, event(12), 20)
  h.clock.now = 9000
  h.calls.recoveries[0].resolve(recovery([wire], 11))
  await pump()
  h.tick()
  assert.deepEqual(h.events().map(value => [value.sequence, value.receipt.kind]), [[11, "recovery"], [12, "live"]])
  assert.deepEqual(h.events()[0].receipt, { kind: "recovery" })
  assert.equal(Object.isFrozen(h.events()[0].receipt), true)
  assert.equal(wire.receipt.kind, "live", "the REST input was not mutated")
  assert.equal(h.events()[1].receipt.connection, ws)
  assert.equal(h.events()[1].receipt.receivedAt, 20)
})

for (const during of [false, true]) {
  test(`same-sequence presence keeps pre-recovery then recovery${during ? " then during-recovery" : ""} ordering`, async t => {
    const h = setup(t)
    const ws = await h.connect()
    const presence = status => event(10, "session.meta.updated", { session: session(SESSION, 10, status) })
    h.send(ws, presence("online"), 1)
    h.send(ws, event(10, "session.subscribed", {}), 2)
    await h.load()
    assert.equal(h.calls.recoveries.length, 1)
    assert.equal(h.calls.pushed[0].receipt.receivedAt, 1)
    if (during) h.send(ws, presence("online"), 3)
    h.calls.recoveries[0].resolve(recovery([presence("offline")]))
    await pump()
    h.tick()
    assert.deepEqual(h.events().map(value => [value.payload.session.connectorStatus, value.receipt.kind]), [
      ["online", "live"], ["offline", "recovery"], ...(during ? [["online", "live"]] : []),
    ])
    assert.equal(h.store.getSnapshot().session.connectorStatus, during ? "online" : "offline")
    assert.equal(h.calls.capabilities.length, 0)
  })
}

test("a refetch encountered during initial drain pauses later facts and releases them after recovery", async t => {
  const h = setup(t)
  const ws = await h.connect()
  h.send(ws, event(10, "session.refetch_required", {}), 1)
  h.send(ws, event(11), 2)
  await h.load()
  assert.equal(h.calls.recoveries.length, 1)
  assert.equal(h.calls.pushed.length, 0, "later facts remain queued while nested recovery is active")
  h.calls.recoveries[0].resolve(recovery())
  await pump()
  h.tick()
  assert.deepEqual(h.events().map(value => value.sequence), [11])
  assert.equal(h.events()[0].receipt.receivedAt, 2)
  assert.equal(h.events()[0].receipt.connection, ws)
  assert.equal(h.store.getSnapshot().nextSeq, 11)
})

test("closed socket callbacks are inert in the reconnect gap and after its successor opens", async t => {
  const h = setup(t)
  const old = await h.connect()
  old.open()
  h.send(old, event(11), 5) // Valid queued data remains associated with this old physical object.
  old.close()
  assert.equal(h.stream.current, false)
  const before = h.calls.parsed.length
  old.open(); h.send(old, event(99), 6); old.close()
  assert.equal(h.stream.current, false)
  assert.equal(h.calls.parsed.length, before)
  assert.equal(h.calls.timers.length, 1)
  t.mock.timers.tick(1200)
  const current = await h.connect(1)
  current.open()
  old.open(); h.send(old, event(100), 7); old.close()
  assert.equal(h.stream.current, true)
  assert.equal(h.calls.parsed.length, before)
  assert.equal(h.calls.timers.length, 1)
  await h.load()
  h.tick()
  assert.equal(h.events()[0].receipt.connection, old)
  assert.equal(h.events()[0].receipt.receivedAt, 5)
  h.send(current, event(12), 8)
  h.tick()
  assert.equal(h.events()[1].receipt.connection, current)
})

test("foreign and duplicate subscription acknowledgements cannot trigger recovery", async t => {
  const h = setup(t)
  const ws = await h.connect()
  h.send(ws, event(10, "session.subscribed", {}, "foreign"), 1)
  await h.load()
  assert.equal(h.calls.recoveries.length, 0)
  h.send(ws, event(10, "session.subscribed", {}), 2)
  h.send(ws, event(10, "session.subscribed", {}), 3)
  assert.equal(h.calls.recoveries.length, 1)
  h.calls.recoveries[0].resolve(recovery())
  await pump()
  h.send(ws, event(10, "session.subscribed", {}), 4)
  assert.equal(h.calls.recoveries.length, 1)
})

for (const outcome of ["resolve", "reject"]) {
  test(`cleanup before a late ticket ${outcome} cannot create sockets or retry timers`, async t => {
    const h = setup(t)
    h.cleanup()
    h.calls.tickets[0][outcome](outcome === "resolve" ? { ticket: "late" } : new Error("late failure"))
    await h.load()
    await pump()
    t.mock.timers.tick(10000)
    assert.equal(h.sockets.length, 0)
    assert.equal(h.calls.timers.length, 0)
    assert.equal(h.store.getSnapshot(), null)
  })
}

for (const reason of ["close", "ticket-failure"]) {
  test(`an already queued ${reason} retry callback cannot issue a duplicate ticket`, async t => {
    const h = setup(t)
    if (reason === "close") (await h.connect()).close()
    else { h.calls.tickets[0].reject(new Error("ticket unavailable")); await pump() }
    assert.equal(h.calls.timers.length, 1)
    const queued = h.calls.timers[0]
    t.mock.timers.tick(queued.delay)
    assert.equal(h.calls.tickets.length, 2)
    queued.callback() // Simulate a stale callback which was already queued before cancellation.
    assert.equal(h.calls.tickets.length, 2)
    const next = await h.connect(1)
    next.open()
    queued.callback()
    assert.equal(h.calls.tickets.length, 2)
    assert.equal(h.stream.current, true)
  })
}

test("a subscribed continuation waiting on recovery cannot act for a replacement socket", async t => {
  const h = setup(t)
  const old = await h.connect()
  await h.load()
  h.send(old, event(10, "session.refetch_required", {}), 1)
  h.send(old, event(10, "session.subscribed", {}), 2) // Waits on the existing recovery.
  assert.equal(h.calls.recoveries.length, 1)
  old.close()
  t.mock.timers.tick(1200)
  const current = await h.connect(1)
  h.send(current, event(10, "session.subscribed", {}), 3)
  h.calls.cursorReads = 0
  h.calls.recoveries[0].resolve(recovery())
  await pump()
  assert.equal(h.calls.recoveries.length, 2, "only the current subscription starts the next recovery")
  assert.equal(h.calls.cursorReads, 2, "the obsolete continuation must return before reading or advancing current state")
  h.calls.recoveries[1].resolve(recovery())
  await pump()
})

for (const succeeds of [true, false]) {
  test(`capability read ${succeeds ? "success" : "failure"} preserves recovery cutover and original live receipts`, async t => {
    const h = setup(t)
    const ws = await h.connect()
    await h.load()
    h.send(ws, event(10, "session.subscribed", {}), 1)
    h.send(ws, event(12, "runtime.capability.updated", { capabilitySet: capabilitySet(false) }), 12)
    h.send(ws, event(13), 13)
    h.calls.recoveries[0].resolve(recovery([event(11, "session.meta.updated", { session: session(SESSION, 11, "online") })], 11))
    await pump()
    assert.equal(h.calls.capabilities.length, 1)
    h.send(ws, event(14, "runtime.capability.updated", { capabilitySet: capabilitySet(true) }), 14)
    h.send(ws, event(15), 15)
    if (succeeds) h.calls.capabilities[0].resolve({ capabilitySet: capabilitySet(false), serverTime: "authoritative" })
    else h.calls.capabilities[0].reject(new Error("read unavailable"))
    await pump()
    h.tick()
    assert.deepEqual(h.events().map(value => value.sequence), succeeds ? [11, 13, 14, 15] : [11, 12, 13, 14, 15])
    assert.deepEqual(h.events().filter(value => value.receipt.kind === "live").map(value => value.receipt.receivedAt), succeeds ? [13, 14, 15] : [12, 13, 14, 15])
    assert.equal(h.store.getSnapshot().effectiveCapabilities.capabilities[0].allowed, true)
    assert.equal(h.events()[0].receipt.kind, "recovery")
  })
}

test("full refetch still clears superseded render-buffer facts and then drains later live data", async t => {
  const h = setup(t)
  const ws = await h.connect()
  await h.load()
  h.send(ws, event(11), 11) // Still in the 30 Hz render buffer.
  h.send(ws, event(12, "session.refetch_required", {}), 12)
  h.calls.recoveries[0].resolve({ ...recovery(), snapshotRequired: true })
  await pump()
  assert.equal(h.calls.loads.length, 2)
  h.send(ws, event(21), 21)
  await h.load(20, [item(20)], 1)
  await pump()
  h.tick()
  assert.deepEqual(h.events().map(value => value.sequence), [21])
  assert.equal(h.events()[0].receipt.receivedAt, 21)
  assert.equal(h.store.getSnapshot().items[0].updatedSeq, 21)
})

test("ordinary Codex revisions still coalesce through the real WS effect and serial owner", async t => {
  const sessionId = "codex-session"
  const h = setup(t, { sessionId, runtime: "codex" })
  const ws = await h.connect()
  await h.load()
  for (let sequence = 11; sequence <= 110; sequence++) {
    h.send(ws, event(sequence, "timeline.item_updated", { item: item(sequence, { sessionId, runtime: "codex", id: "codex-item" }) }, sessionId), sequence)
  }
  h.tick()
  assert.equal(h.calls.pushed.length, 100)
  assert.equal(h.events().length, 1)
  assert.equal(h.events()[0].sequence, 110)
  assert.equal(h.events()[0].receipt.receivedAt, 110)
  assert.equal(h.store.getSnapshot().items[0].content.text, "canonical-110")
})

test("cleanup discards pending batches and all subsequent callbacks without touching the clock", async t => {
  const h = setup(t)
  const ws = await h.connect()
  await h.load()
  h.send(ws, event(11), 11)
  const before = h.calls.order.length
  h.cleanup()
  ws.open(); h.send(ws, event(12), 12); ws.close()
  t.mock.timers.tick(10000)
  assert.equal(h.calls.order.length, before)
  assert.equal(h.events().length, 0)
  assert.equal(h.calls.timers.length, 0)
  assert.equal(h.stream.current, false)
})

for (const budget of ["count", "bytes"]) {
  test(`actual initial WS queue overflow by ${budget} drops uncommitted frames and recovers from processed cursor`, async t => {
    const h = setup(t)
    const ws = await h.connect()
    const wire = event(11)
    if (budget === "bytes") wire.payload.padding = "x".repeat(900000)
    const count = budget === "count" ? 129 : 5
    for (let index = 0; index < count; index++) h.send(ws, { ...wire, sequence: 11 + index, cursor: `seq:${11 + index}` }, index)
    assert.equal(ws.closed, true)
    assert.equal(h.calls.pushed.length, 0)
    assert.equal(h.cursor.current(SESSION), 0, "uncommitted queue cannot advance cursor")
    h.send(ws, event(999), 999)
    await h.load()
    h.tick()
    assert.equal(h.calls.pushed.length, 0, "overflow discarded the raw queue")
    t.mock.timers.tick(1200)
    const current = await h.connect(1)
    h.send(current, event(10, "session.subscribed", {}), 1000)
    assert.equal(h.calls.recoveries.at(-1).args[2], "seq:10")
    h.calls.recoveries.at(-1).resolve(recovery([event(11)], 11))
    await pump()
    h.tick()
    assert.deepEqual(h.events().map(value => [value.sequence, value.receipt.kind]), [[11, "recovery"]])
    assert.equal(h.store.getSnapshot().items[0].updatedSeq, 11)
  })
}

test("oversized actual WS frame closes its preview owner before parse and reconnects from last processed event", async t => {
  const { h, ws } = await subscribed(t)
  h.send(ws, event(11), 100)
  h.tick()
  const owner = h.previewLifecycleRef.current.capture().owner
  const parsed = h.calls.parsed.length
  h.send(ws, "x".repeat(1024 * 1024 + 1), 200)
  assert.equal(ws.closed, true)
  assert.equal(owner.closed(), true)
  assert.equal(h.store.getSnapshot().openCodePreview, null)
  assert.equal(h.calls.parsed.length, parsed)
  assert.equal(h.cursor.current(SESSION), 11)
  h.send(ws, event(999), 300)
  assert.equal(h.calls.parsed.length, parsed)
  t.mock.timers.tick(1200)
  const current = await h.connect(1)
  h.send(current, event(11, "session.subscribed", {}), 400)
  assert.equal(h.calls.recoveries.at(-1).args[2], "seq:11")
  h.calls.recoveries.at(-1).resolve(recovery([event(12)], 12))
  await pump()
  h.tick()
  assert.equal(h.store.getSnapshot().items[0].updatedSeq, 12)
  assert.equal(h.store.getSnapshot().openCodePreview, null, "recovery cannot activate a preview")
})

async function subscribed(t, { seeds = [item(10)], ...options } = {}) {
  const h = setup(t, options)
  const ws = await h.connect()
  h.send(ws, event(10, "session.subscribed", {}, options.sessionId ?? SESSION), 1)
  await h.load(10, seeds)
  h.calls.recoveries[0].resolve(recovery())
  await pump()
  return { h, ws }
}

test("actual effect atomically publishes canonical items and the live owner view after cold snapshot seeding", async t => {
  const { h, ws } = await subscribed(t)
  const owner = h.previewLifecycleRef.current.capture().owner
  assert.equal(owner.view(), null, "the initial raw marker is cold")
  const before = h.store.getSnapshot()
  const count = h.calls.publications.length
  h.send(ws, event(11), 100)
  assert.equal(h.store.getSnapshot(), before, "receipt alone does not publish")
  assert.equal(owner.view(), null, "receipt alone does not advance the gate")
  h.tick()
  const after = h.store.getSnapshot()
  assert.equal(h.calls.publications.length, count + 1)
  assert.equal(h.calls.publications.at(-1), after)
  assert.equal(after.openCodePreview, owner.view())
  assert.equal(after.openCodePreview.overlays[0].text, "private-11")
  assert.equal(after.openCodePreview.overlays[0].expiresAt, 100 + OPENCODE_PREVIEW_TTL_MS)
  assert.equal(after.items[0].content.text, "canonical-11")
  assert.equal(JSON.stringify(after.items).includes("livePreview"), false)
  assert.equal(JSON.stringify(after.items).includes("receipt"), false)
  assert.equal(after.nextSeq, 11)
})

test("actual live ingress cold-seeds every unknown preview ID and part before activation", async t => {
  const { h, ws } = await subscribed(t, { seeds: [] })
  h.send(ws, event(11), 100)
  h.tick()
  assert.equal(h.store.getSnapshot().openCodePreview, null, "unknown first pair is cold")
  h.send(ws, event(12), 200)
  h.tick()
  assert.equal(h.store.getSnapshot().openCodePreview.overlays[0].previewId, "A")
  h.send(ws, event(13, "timeline.item_updated", { item: item(13, { preview: "B" }) }), 300)
  h.tick()
  assert.equal(h.store.getSnapshot().openCodePreview, null, "unknown preview ID retires A but stays cold")
  h.send(ws, event(14, "timeline.item_updated", { item: item(14, { preview: "B" }) }), 400)
  h.tick()
  assert.equal(h.store.getSnapshot().openCodePreview.overlays[0].previewId, "B")
  const other = `opencode-item-${"c".repeat(64)}`
  h.send(ws, event(15, "timeline.item_updated", { item: item(15, { id: other }) }), 500)
  h.tick()
  assert.equal(h.store.getSnapshot().openCodePreview.overlays.length, 1, "a new part is also cold")
  h.send(ws, event(16, "timeline.item_updated", { item: item(16, { id: other }) }), 600)
  h.tick()
  assert.equal(h.store.getSnapshot().openCodePreview.overlays.length, 2)
})

test("a forged REST live receipt can only seed cold state, never activate a preview", async t => {
  const h = setup(t)
  const ws = await h.connect()
  await h.load()
  h.send(ws, event(10, "session.subscribed", {}), 10)
  const wire = event(11)
  wire.receipt = { kind: "live", connection: ws, receivedAt: 100 }
  h.clock.now = 100
  h.calls.recoveries[0].resolve(recovery([wire], 11))
  await pump()
  h.tick()
  assert.equal(h.store.getSnapshot().items[0].updatedSeq, 11)
  assert.equal(h.store.getSnapshot().openCodePreview, null)
  assert.equal(h.previewLifecycleRef.current.capture().owner.nextExpiry(), null)
  assert.deepEqual(h.events()[0].receipt, { kind: "recovery" })
  h.send(ws, event(12), 200)
  h.tick()
  assert.equal(h.store.getSnapshot().openCodePreview.overlays[0].keyVersion, 12)
})

for (const request of ["initial", "refetch", "recovery"]) {
  test(`late ${request} HTTP data cannot seed the replacement physical WS`, async t => {
    const h = setup(t)
    const old = await h.connect()
    if (request !== "initial") await h.load()
    if (request === "refetch") {
      h.send(old, event(10, "session.refetch_required", {}), 1)
      h.calls.recoveries[0].resolve({ ...recovery(), snapshotRequired: true })
      await pump()
      assert.equal(h.calls.loads.length, 2)
    } else if (request === "recovery") {
      h.send(old, event(10, "session.subscribed", {}), 1)
    }
    const oldOwner = h.previewLifecycleRef.current.capture().owner
    old.close()
    t.mock.timers.tick(1200)
    const current = await h.connect(1)
    h.send(current, event(10, "session.subscribed", {}), 2)
    const owner = h.previewLifecycleRef.current.capture().owner
    assert.notEqual(owner, oldOwner)
    assert.equal(oldOwner.closed(), true)
    if (request === "recovery") h.calls.recoveries[0].resolve(recovery([event(11)], 11))
    else await h.load(11, [item(11)], request === "initial" ? 0 : 1)
    await pump()
    h.calls.recoveries.at(-1).resolve(recovery([], 11))
    await pump()
    h.tick()
    assert.equal(h.store.getSnapshot().items[0].updatedSeq, 11, "canonical HTTP data still merges")
    assert.equal(owner.view(), null)
    h.send(current, event(12), 100)
    h.tick()
    assert.equal(owner.view(), null, "old HTTP marker did not warm the new owner")
    h.send(current, event(13), 200)
    h.tick()
    assert.equal(owner.view().overlays[0].keyVersion, 13)
  })
}

test("an expiry-only callback removes the view without changing canonical state or event progress", async t => {
  const { h, ws } = await subscribed(t)
  h.send(ws, event(11), 100)
  h.tick()
  const before = h.store.getSnapshot()
  const cursor = h.cursor.current(SESSION)
  const publications = h.calls.publications.length
  const resolved = h.calls.resolved.length
  const batches = h.calls.batches.length
  h.clock.now = 100 + OPENCODE_PREVIEW_TTL_MS
  t.mock.timers.tick(OPENCODE_PREVIEW_TTL_MS)
  const after = h.store.getSnapshot()
  assert.equal(after.openCodePreview, null)
  assert.equal(after.items, before.items)
  assert.equal(after.session, before.session)
  assert.equal(after.nextSeq, before.nextSeq)
  assert.equal(after.eventCursor, before.eventCursor)
  assert.equal(h.cursor.current(SESSION), cursor)
  assert.equal(h.calls.publications.length, publications + 1)
  assert.equal(h.calls.resolved.length, resolved)
  assert.equal(h.calls.batches.length, batches)
  assert.equal(h.previewLifecycleRef.current.capture().owner.nextExpiry(), null)
})

for (const invalidation of ["reschedule", "reconnect", "cleanup"]) {
  test(`a queued expiry callback is inert after ${invalidation}`, async t => {
    const { h, ws } = await subscribed(t)
    h.send(ws, event(11), 100)
    h.tick()
    const stale = h.calls.timers.at(-1)
    assert.equal(stale.delay, OPENCODE_PREVIEW_TTL_MS)
    if (invalidation === "reschedule") {
      h.send(ws, event(12), 200)
      h.tick()
    } else if (invalidation === "reconnect") {
      ws.close()
      t.mock.timers.tick(1200)
      await h.connect(1)
    } else h.cleanup()
    const before = h.store.getSnapshot()
    const order = h.calls.order.length
    const publications = h.calls.publications.length
    const timers = h.calls.timers.length
    stale.callback()
    assert.equal(h.store.getSnapshot(), before)
    assert.equal(h.calls.order.length, order, "stale callback must not even read the clock")
    assert.equal(h.calls.publications.length, publications)
    assert.equal(h.calls.timers.length, timers)
  })
}

for (const runtime of ["opencode", "codex"]) {
  test(`repeated foreground signals reconnect ${runtime === "opencode" ? "OpenCode once" : "no Codex socket"}`, async t => {
    const h = setup(t, { runtime })
    const ws = await h.connect()
    await h.load()
    const delayed = [...h.document.listeners.get("visibilitychange"), ...h.window.listeners.get("blur"), ...h.window.listeners.get("focus")]
    h.window.emit("blur")
    h.document.visibilityState = "hidden"
    h.document.emit("visibilitychange")
    h.window.emit("blur")
    h.window.emit("focus")
    assert.equal(h.calls.tickets.length, 1, "focus while hidden is ignored")
    h.document.visibilityState = "visible"
    h.document.emit("visibilitychange")
    h.window.emit("focus")
    h.document.emit("visibilitychange")
    h.window.emit("focus")
    assert.equal(h.calls.tickets.length, runtime === "opencode" ? 2 : 1)
    assert.equal(ws.closed, runtime === "opencode")
    if (runtime === "opencode") await h.connect(1)
    h.cleanup()
    assert.equal(h.previewLifecycleRef.current, null)
    for (const listeners of [...h.document.listeners.values(), ...h.window.listeners.values()]) assert.equal(listeners.size, 0)
    const before = h.store.getSnapshot()
    const order = h.calls.order.length
    for (const callback of delayed) callback()
    assert.equal(h.store.getSnapshot(), before)
    assert.equal(h.calls.order.length, order)
    assert.equal(h.calls.tickets.length, runtime === "opencode" ? 2 : 1)
  })
}

for (const runtime of ["opencode", "codex"]) {
  test(`startup hidden then visible before the first ${runtime} snapshot keeps the deferred foreground fence`, async t => {
    const h = setup(t, { runtime, visibility: "hidden" })
    const ws = await h.connect()
    h.document.visibilityState = "visible"
    h.document.emit("visibilitychange")
    h.window.emit("focus")
    assert.equal(h.calls.tickets.length, 1, "runtime identity is not known yet")
    await h.load()
    assert.equal(h.calls.tickets.length, runtime === "opencode" ? 2 : 1)
    assert.equal(ws.closed, runtime === "opencode")
    h.document.emit("visibilitychange")
    h.window.emit("focus")
    assert.equal(h.calls.tickets.length, runtime === "opencode" ? 2 : 1)
  })
}

test("a later pure merge failure leaves both the canonical store and gate at their pre-batch state", async t => {
  const { h, ws } = await subscribed(t)
  const owner = h.previewLifecycleRef.current.capture().owner
  const before = h.store.getSnapshot()
  const publications = h.calls.publications.length
  h.fault.mergeSequence = 12
  h.send(ws, event(11), 100)
  h.send(ws, event(12), 200)
  assert.throws(() => h.tick(), /fixture pure merge failure/)
  assert.equal(h.store.getSnapshot(), before)
  assert.equal(h.calls.publications.length, publications)
  assert.equal(owner.view(), null)
  assert.equal(owner.nextExpiry(), null)
  h.fault.mergeSequence = null
  h.send(ws, event(13, "timeline.item_updated", { item: item(13, { keyVersion: 11 }) }), 300)
  h.tick()
  assert.equal(h.store.getSnapshot().items[0].updatedSeq, 13)
  assert.equal(owner.view().overlays[0].keyVersion, 11, "failed batch did not consume marker version 11")
})

test("notification failure occurs after atomic commit and cannot replay or renew the gate", async t => {
  const { h, ws } = await subscribed(t)
  const owner = h.previewLifecycleRef.current.capture().owner
  const unsubscribe = h.store.subscribe(() => { throw new Error("fixture notification failure") })
  h.send(ws, event(11), 100)
  assert.throws(() => h.tick(), /Session state notification failed/)
  unsubscribe()
  const committed = h.store.getSnapshot()
  assert.equal(committed.items[0].updatedSeq, 11)
  assert.equal(committed.openCodePreview, owner.view())
  const expiry = owner.nextExpiry()
  assert.equal(expiry, 100 + OPENCODE_PREVIEW_TTL_MS)
  const merges = h.calls.merges.length
  h.tick()
  assert.equal(h.calls.merges.length, merges, "failed notification does not replay the already committed batch")
  h.send(ws, event(12, "timeline.item_updated", { item: item(12, { keyVersion: 11 }) }), 200)
  h.tick()
  assert.equal(h.store.getSnapshot().items[0].updatedSeq, 12)
  assert.equal(owner.view(), committed.openCodePreview, "duplicate version preserves the cached view")
  assert.equal(owner.nextExpiry(), expiry, "duplicate version cannot renew its TTL")
})

test("backgrounding immediately drops an active preview, continues canonical data, and resumes with a cold owner", async t => {
  const { h, ws } = await subscribed(t)
  h.send(ws, event(11), 100)
  h.tick()
  const owner = h.previewLifecycleRef.current.capture().owner
  const expiry = h.calls.timers.at(-1)
  const canonical = h.store.getSnapshot().items
  h.window.emit("blur")
  assert.equal(owner.closed(), true)
  assert.equal(h.store.getSnapshot().openCodePreview, null)
  assert.equal(h.store.getSnapshot().items, canonical)
  const order = h.calls.order.length
  expiry.callback()
  assert.equal(h.calls.order.length, order)
  h.send(ws, event(12), 200)
  h.tick()
  assert.equal(h.store.getSnapshot().items[0].updatedSeq, 12)
  assert.equal(h.store.getSnapshot().openCodePreview, null)
  h.window.emit("focus")
  const current = await h.connect(1)
  h.send(current, event(12, "session.subscribed", {}), 300)
  h.calls.recoveries.at(-1).resolve(recovery([], 12))
  await pump()
  h.send(current, event(13), 400)
  h.tick()
  assert.equal(h.store.getSnapshot().openCodePreview, null, "old foreground owner did not warm the successor")
  h.send(current, event(14), 500)
  h.tick()
  assert.equal(h.store.getSnapshot().openCodePreview.overlays[0].keyVersion, 14)
})

test("socket-close notification failure still drops the owner and schedules exactly one reconnect", async t => {
  const { h, ws } = await subscribed(t)
  h.send(ws, event(11), 100)
  h.tick()
  const owner = h.previewLifecycleRef.current.capture().owner
  const unsubscribe = h.store.subscribe(() => { throw new Error("fixture notification failure") })
  assert.throws(() => ws.close(), /Session state notification failed/)
  unsubscribe()
  assert.equal(owner.closed(), true)
  assert.equal(h.store.getSnapshot().openCodePreview, null)
  assert.equal(h.calls.timers.at(-1).delay, 1200)
  t.mock.timers.tick(1200)
  assert.equal(h.calls.tickets.length, 2)
  const current = await h.connect(1)
  current.open()
  ws.close()
  assert.equal(h.calls.tickets.length, 2)
  assert.equal(h.stream.current, true)
})

test("running OpenCode events still update process ownership and queue depth", () => {
  const initial = snapshot()
  const state = { sessionId:SESSION, runtime:"opencode", status:"running", updatedSeq:10,
    selections:{},metadata:{processActive:false,inboxCount:1,blockingPending:false} }
  for (const patch of [{processActive:true},{inboxCount:0},{blockingPending:true}]) {
    const next = {...state,updatedSeq:11,metadata:{...state.metadata,...patch}}
    const merged = helpers.mergeSessionEvent({...initial,state},event(11,"runtime.state.updated",{state:next}))
    assert.equal(merged.state.updatedSeq,11)
    assert.deepEqual(merged.state.metadata,next.metadata)
  }
  assert.equal(helpers.runtimeStatesSemanticallyEqual(state,{...state,metadata:{...state.metadata,observed:23}}),true)
})
