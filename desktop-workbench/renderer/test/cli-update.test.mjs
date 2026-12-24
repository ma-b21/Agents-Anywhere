import assert from "node:assert/strict"
import test from "node:test"
import { cliOffer, watchCliUpdate } from "../src/features/dashboard/cli-update.ts"

const offer = { state: "available", currentVersion: "0.180.0", version: "0.190.0" }
const flush = () => new Promise((resolve) => setImmediate(resolve))

test("polling cannot approve a CLI update, clicks are exact and single flight", async () => {
  const calls = [], states = []
  let next
  const schedule = (run) => { next = run; return () => { next = null } }
  const watcher = watchCliUpdate(async (version) => {
    calls.push(version)
    return { ...offer, state: version ? "installing" : calls.length > 3 ? "ready" : "available" }
  }, (s) => states.push(s?.state), assert.fail, schedule)
  await flush()
  next()
  await flush()
  watcher.install("0.191.0")
  assert.deepEqual(calls, [undefined, undefined])
  watcher.install(offer.version)
  watcher.install(offer.version)
  await flush()
  next()
  await flush()
  watcher.install(offer.version)
  assert.deepEqual(calls, [undefined, undefined, "0.190.0", undefined])
  assert.equal(states.at(-1), "ready")
  watcher.stop()
  assert.equal(next, null)
})

test("old servers and stale runtime responses never offer an update", async () => {
  const states = []
  for (const state of ["off", "unavailable", "current"]) assert.equal(cliOffer({ ...offer, state }), null)
  assert.equal(cliOffer({ ...offer, version: "nightly" }), null)
  const watcher = watchCliUpdate(async () => offer, s => states.push(s), assert.fail)
  watcher.stop()
  await flush()
  assert.deepEqual(states, [])
})

test("an unconfirmed POST is reconciled with a read, never auto-retried", async () => {
  const calls = []
  let next, errors = 0
  const watcher = watchCliUpdate(async (v) => {
    calls.push(v)
    if (v) throw Error("lost ACK")
    return offer
  }, () => {}, () => errors++, (run) => { next = run; return () => {} })
  await flush()
  watcher.install(offer.version)
  await flush()
  next()
  await flush()
  assert.equal(errors, 1)
  assert.deepEqual(calls, [undefined, offer.version, undefined])
  watcher.stop()
})
