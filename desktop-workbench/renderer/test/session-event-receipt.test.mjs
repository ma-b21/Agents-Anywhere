import assert from "node:assert/strict"
import { readFileSync } from "node:fs"
import test from "node:test"
import ts from "typescript"
import { registerSource } from "./helpers/onboarding-source.mjs"

const loader = registerSource()
const eventState = await import("../src/components/session/session-event-state.ts")
const { createSessionEventBuffer, SESSION_EVENT_FLUSH_MS } = await import("../src/components/session/session-event-buffer.ts")
const { createSessionRemoteStore } = await import("../src/components/session/session-remote-store.ts")
const { mergeTimelineItems, mergeTimelineSnapshot } = await import("../src/components/session/optimistic-timeline.ts")
const { nextTimelineResetVersion } = await import("../src/components/session/session-review-history.ts")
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
function item(sequence, { sessionId = SESSION, preview = "A", runtime = "opencode", id = `opencode-item-${"b".repeat(64)}` } = {}) {
  return {
    id, sessionId, type: "message", status: "running", role: "assistant", orderSeq: 1,
    updatedSeq: sequence, revision: sequence, contentHash: `hash-${sequence}`,
    source: { runtime, runtimeId: "fixture", itemType: "text" },
    content: { kind: "markdown", text: `canonical-${sequence}`,
      ...(runtime === "opencode" ? { opencodeProjection: {
        version: 1, sourceGeneration: GENERATION, hidden: false, partial: false,
        ...(preview === null ? {} : { livePreview: { version: 1, provisional: true, previewId: preview, keyVersion: sequence, text: `private-${sequence}` } }),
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
function session(sessionId = SESSION, sequence = 10, status = "offline") {
  return { id: sessionId, runtime: "opencode", runtimeId: "fixture", updatedSeq: sequence, connectorStatus: status, takeover: true }
}
function snapshot(sessionId = SESSION, sequence = 10, items = []) {
  return helpers.sessionStateFromSnapshot({
    session: session(sessionId, sequence), state: null, timeline: { items, nextSeq: sequence, hasMore: false },
    notices: [], catalogs: {}, effectiveCapabilities: null, eventCursor: `seq:${sequence}`, serverTime: "snapshot",
  })
}
const recovery = (events = [], sequence = 10) => ({ events, nextCursor: `seq:${sequence}`, snapshotRequired: false })
const capabilitySet = allowed => ({ capabilities: [{ capabilityId: "session.send_message", version: "1", supported: true, available: true, allowed }] })

function setup(t, { sessionId = SESSION, parseDelay = 0 } = {}) {
  t.mock.timers.enable({ apis: ["setTimeout"] })
  const store = createSessionRemoteStore(null)
  const calls = { tickets: [], loads: [], recoveries: [], capabilities: [], timers: [], parsed: [], order: [], batches: [], pushed: [], resolved: [], errors: [], loading: [], sessions: [], cursorReads: 0 }
  const sockets = []
  const clock = { now: 0 }
  const stream = { current: false }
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
    ...eventState, ...helpers, nextTimelineResetVersion,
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
    window: {
      setTimeout: (callback, delay) => {
        const id = setTimeout(callback, delay)
        calls.timers.push({ id, callback, delay })
        return id
      },
      clearTimeout: id => clearTimeout(id),
    },
    streamConnectedRef: stream, tSessionRef: { current: key => key },
    setError: value => calls.errors.push(value), setLoading: value => calls.loading.push(value),
  }
  const cleanup = evaluate(`const effect = ${effects[0].getText(ast)};`, bindings, "effect()")
  t.after(cleanup)
  return {
    calls, sockets, store, clock, stream, cursor, cleanup,
    async connect(index = 0) { calls.tickets[index].resolve({ ticket: `ticket-${index}` }); await pump(); return sockets.at(-1) },
    async load(sequence = 10, items = [], index = 0) { calls.loads[index].resolve(snapshot(sessionId, sequence, items)); await pump() },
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
  const h = setup(t, { sessionId })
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
