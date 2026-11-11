import assert from "node:assert/strict"
import test from "node:test"
import { createSessionRemoteStore } from "../src/components/session/session-remote-store.ts"

test("snapshots and owner methods have stable identities and no read side effects", () => {
  const initial = Object.freeze({ sequence: 10, body: "canonical" })
  const store = createSessionRemoteStore(initial)
  assert.equal(store.getSnapshot(), initial)
  assert.equal(store.getSnapshot(), store.getSnapshot())
  assert.ok(Object.isFrozen(store))
  const { update, subscribe, getSnapshot } = store
  store.update(initial)
  assert.deepEqual([store.update, store.subscribe, store.getSnapshot], [update, subscribe, getSnapshot])
})

test("business updaters execute once synchronously and mixed writes cannot lose updates", () => {
  const store = createSessionRemoteStore(0)
  let calls = 0
  store.update(previous => { calls++; assert.equal(previous, 0); return 1 })
  assert.equal(calls, 1)
  assert.equal(store.getSnapshot(), 1)
  store.update(10)
  store.update(previous => previous + 1)
  store.update(previous => previous + 1)
  assert.equal(store.getSnapshot(), 12)
})

test("notifications see the complete committed canonical and overlay snapshot", () => {
  const store = createSessionRemoteStore({ sequence: 10, overlays: [] })
  const observations = []
  store.subscribe(() => observations.push(store.getSnapshot()))
  const overlay = Object.freeze({ partId: "part", text: "provisional" })
  store.update(current => ({ sequence: current.sequence + 1, overlays: [overlay] }))
  assert.deepEqual(observations, [{ sequence: 11, overlays: [overlay] }])
  const canonicalSequence = store.getSnapshot().sequence
  store.update(current => ({ ...current, overlays: [] })) // TTL-only publish.
  assert.equal(observations.length, 2)
  assert.equal(observations[1].sequence, canonicalSequence)
  assert.deepEqual(observations[1].overlays, [])
})

test("Object.is noops do not notify, including NaN but distinguishing signed zero", () => {
  const store = createSessionRemoteStore(NaN)
  let notifications = 0
  store.subscribe(() => notifications++)
  store.update(NaN)
  assert.equal(notifications, 0)
  store.update(0)
  store.update(-0)
  assert.equal(notifications, 2)
})

test("failed updater leaves the stored reference and subscriptions unchanged", () => {
  const initial = Object.freeze({ sequence: 1 })
  const store = createSessionRemoteStore(initial)
  let notifications = 0
  store.subscribe(() => notifications++)
  assert.throws(() => store.update(() => { throw new Error("fixture") }), /fixture/)
  assert.equal(store.getSnapshot(), initial)
  assert.equal(notifications, 0)
  store.update({ sequence: 2 })
  assert.equal(notifications, 1)
})

test("reference rollback cannot undo a callback's external mutation", () => {
  const external = { touched: false }
  const store = createSessionRemoteStore(1)
  assert.throws(() => store.update(() => { external.touched = true; throw new Error("fixture") }))
  assert.equal(store.getSnapshot(), 1)
  assert.equal(external.touched, true)
})

test("recursive writes inside an updater are refused without partial store commit", () => {
  const store = createSessionRemoteStore(0)
  let notifications = 0
  store.subscribe(() => notifications++)
  assert.throws(() => store.update(() => { store.update(99); return 1 }), /recursively write/)
  assert.equal(store.getSnapshot(), 0)
  assert.equal(notifications, 0)
  store.update(2)
  assert.equal(store.getSnapshot(), 2)
})

test("duplicate subscriptions clean up independently and idempotently", () => {
  const store = createSessionRemoteStore(0)
  let calls = 0
  const listener = () => calls++
  const first = store.subscribe(listener)
  const second = store.subscribe(listener)
  store.update(1)
  assert.equal(calls, 2)
  first(); first()
  store.update(2)
  assert.equal(calls, 3)
  second(); second()
  store.update(3)
  assert.equal(calls, 3)
})

test("removing another listener during notification prevents its late call", () => {
  const store = createSessionRemoteStore(0)
  const order = []
  let removeSecond
  store.subscribe(() => { order.push("first"); removeSecond() })
  removeSecond = store.subscribe(() => order.push("second"))
  store.update(1)
  assert.deepEqual(order, ["first"])
})

test("notification-phase writes execute once synchronously without recursive notification", () => {
  const store = createSessionRemoteStore(0)
  const order = []
  let updaterCalls = 0
  store.subscribe(() => {
    order.push(["first", store.getSnapshot()])
    if (store.getSnapshot() === 1) {
      store.update(current => { updaterCalls++; return current + 1 })
      order.push(["committed", store.getSnapshot()])
    }
  })
  store.subscribe(() => order.push(["second", store.getSnapshot()]))
  store.update(1)
  assert.equal(updaterCalls, 1)
  assert.deepEqual(order, [["first", 1], ["committed", 2], ["second", 2], ["first", 2], ["second", 2]])
})

test("notification errors do not roll back or starve other subscribers", () => {
  const store = createSessionRemoteStore(0)
  const failure = new Error("subscriber fixture")
  const removeBad = store.subscribe(() => { throw failure })
  const seen = []
  store.subscribe(() => seen.push(store.getSnapshot()))
  assert.throws(() => store.update(1), error => error instanceof AggregateError && error.errors[0] === failure)
  assert.equal(store.getSnapshot(), 1)
  assert.deepEqual(seen, [1])
  removeBad()
  store.update(2)
  assert.deepEqual(seen, [1, 2])
})

test("cycles are bounded and a later valid update can still notify", () => {
  const store = createSessionRemoteStore(0)
  let calls = 0
  const removeCycle = store.subscribe(() => { calls++; store.update(value => value + 1) })
  assert.throws(() => store.update(1), error => error instanceof AggregateError && error.errors.some(value => /cycle exceeded/.test(value.message)))
  assert.equal(calls, 64)
  assert.equal(store.getSnapshot(), 65)
  removeCycle()
  let seen
  store.subscribe(() => { seen = store.getSnapshot() })
  store.update(100)
  assert.equal(seen, 100)
})

test("old component owners and retained setters cannot mutate a successor store", () => {
  const old = createSessionRemoteStore({ sessionId: "A", sequence: 10 })
  const next = createSessionRemoteStore({ sessionId: "B", sequence: 1 })
  let oldNotifications = 0
  const cleanup = old.subscribe(() => oldNotifications++)
  cleanup()
  old.update(current => ({ ...current, sequence: 999 }))
  assert.deepEqual(next.getSnapshot(), { sessionId: "B", sequence: 1 })
  assert.equal(oldNotifications, 0)
})

test("10,000 sequential functional updates have no retained history or missed sequence", () => {
  const store = createSessionRemoteStore({ sequence: 0 })
  let calls = 0
  const cleanup = store.subscribe(() => calls++)
  for (let index = 1; index <= 10000; index++) store.update(current => ({ sequence: current.sequence + 1 }))
  cleanup()
  assert.equal(store.getSnapshot().sequence, 10000)
  assert.equal(calls, 10000)
})
