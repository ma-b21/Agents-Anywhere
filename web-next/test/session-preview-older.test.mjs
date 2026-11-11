import assert from "node:assert/strict"
import { readFileSync } from "node:fs"
import test from "node:test"
import ts from "typescript"
import { registerSource } from "./helpers/onboarding-source.mjs"

const loader = registerSource()
const { createSessionRemoteStore } = await import("../src/components/session/session-remote-store.ts")
const { mergeTimelineItems } = await import("../src/components/session/optimistic-timeline.ts")
loader.deregister()

const source = readFileSync(new URL("../src/components/session-detail.tsx", import.meta.url), "utf8")
const ast = ts.createSourceFile("session-detail.tsx", source, ts.ScriptTarget.Latest, true, ts.ScriptKind.TSX)
let callback
function visit(node) {
  if (ts.isVariableDeclaration(node) && node.name.getText(ast) === "loadOlderTimeline") callback = node.initializer.arguments[0]
  ts.forEachChild(node, visit)
}
visit(ast)
assert.ok(callback, "actual production older callback")
const js = ts.transpileModule(`const callback = ${callback.getText(ast)};`, { compilerOptions: { target: ts.ScriptTarget.ES2022, module: ts.ModuleKind.ESNext } }).outputText

function deferred() {
  let resolve, reject
  const promise = new Promise((ok, fail) => { resolve = ok; reject = fail })
  return { promise, resolve, reject }
}
const item = (id, seq) => ({ id, sessionId: "A", updatedSeq: seq, orderSeq: seq, source: {}, content: {} })
function setup() {
  const store = createSessionRemoteStore({ session: { id: "A" }, items: [item("current", 10)], nextSeq: 10, hasMore: true })
  const calls = { loading: [], errors: [], requests: [], cold: [], scheduled: 0 }
  const request = deferred()
  const loading = { current: false }
  const prepend = { current: null }
  const activeSession = { current: "A" }
  let attempt = { owner: "old socket" }
  const lifecycle = {
    sessionId: "A", capture: () => attempt,
    cold: (...args) => { calls.cold.push(args); return args[2] },
    scheduled: () => { calls.scheduled++ },
  }
  const lifecycleRef = { current: lifecycle }
  const bindings = {
    loadingOlderRef: loading, loadingOlder: false, state: store.getSnapshot(), sessionId: "A", token: "fixture",
    previewLifecycleRef: lifecycleRef, activeSessionIdRef: activeSession,
    timelineRef: { current: { scrollHeight: 1000, scrollTop: 40 } }, pendingPrependScrollRestoreRef: prepend,
    TIMELINE_PAGE_LIMIT: 100, mergeTimelineItems, setState: store.update,
    setLoadingOlder: value => calls.loading.push(value), tSession: key => key,
    dashboardApi: { getSessionTimelineBefore: (...args) => { calls.requests.push(args); return request.promise } },
    toast: { error: message => calls.errors.push(message) },
  }
  const load = new Function(...Object.keys(bindings), `${js}; return callback;`)(...Object.values(bindings))
  return { store, calls, request, loading, prepend, activeSession, lifecycle, lifecycleRef, load,
    replaceSocket: () => { attempt = { owner: "successor socket" } }, currentAttempt: () => attempt }
}
const page = items => ({ items, hasMore: false, nextSeq: 11, serverTime: "page" })

for (const backToA of [false, true]) {
  for (const reject of [false, true]) {
    test(`actual older callback isolates A→B${backToA ? "→A" : ""} late ${reject ? "failure" : "success"}`, async () => {
      const h = setup()
      const pending = h.load()
      const replacement = { currentSession: backToA ? "A" : "B" }
      h.activeSession.current = backToA ? "A" : "B"
      h.lifecycleRef.current = { sessionId: h.activeSession.current }
      h.prepend.current = replacement
      h.loading.current = false
      const before = h.store.getSnapshot()
      if (reject) h.request.reject(new Error("old page failure"))
      else h.request.resolve(page([item("old", 9)]))
      await pending
      assert.equal(h.store.getSnapshot(), before)
      assert.equal(h.prepend.current, replacement)
      assert.equal(h.loading.current, false)
      assert.deepEqual(h.calls.loading, [true], "no late loading mutation for successor UI")
      assert.deepEqual(h.calls.errors, [])
      assert.deepEqual(h.calls.cold, [])
      assert.equal(h.calls.scheduled, 0)
    })
  }
}

test("actual older callback captures physical attempt before await while allowing same-session canonical pagination", async () => {
  const h = setup()
  const captured = h.currentAttempt()
  const pending = h.load()
  h.replaceSocket()
  const raw = item("old", 9)
  h.request.resolve(page([raw]))
  await pending
  assert.deepEqual(h.store.getSnapshot().items.map(value => value.id), ["old", "current"])
  assert.equal(h.calls.cold.length, 1)
  assert.equal(h.calls.cold[0][0], captured)
  assert.notEqual(captured, h.currentAttempt())
  assert.equal(h.calls.cold[0][3][0], raw)
  assert.deepEqual(h.prepend.current, { scrollHeight: 1000, scrollTop: 40 })
  assert.deepEqual(h.calls.loading, [true, false])
  assert.equal(h.calls.scheduled, 1)
})

test("actual older callback retains current same-sequence winner and schedules after committed notification errors", async () => {
  const h = setup()
  const current = h.store.getSnapshot().items[0]
  h.store.subscribe(() => { throw new Error("listener failure after commit") })
  const pending = h.load()
  h.request.resolve(page([{ ...item("current", 10), content: { text: "loser" } }]))
  await pending
  assert.equal(h.store.getSnapshot().items[0], current)
  assert.equal(h.calls.cold[0][1].items[0], current)
  assert.equal(h.calls.cold[0][2].items[0], current)
  assert.equal(h.calls.scheduled, 1)
  assert.equal(h.calls.cold.length, 1)
  assert.deepEqual(h.calls.loading, [true, false])
})

test("actual older callback rejects a second concurrent read and always releases current loading after failure", async () => {
  const h = setup()
  const pending = h.load()
  await h.load()
  assert.equal(h.calls.requests.length, 1)
  h.request.reject(new Error("current page failed"))
  await pending
  assert.deepEqual(h.calls.errors, ["current page failed"])
  assert.deepEqual(h.calls.loading, [true, false])
  assert.equal(h.loading.current, false)
})
