import assert from "node:assert/strict"
import { readFileSync } from "node:fs"
import test from "node:test"
import { JSDOM } from "jsdom"
import { registerSource } from "./helpers/onboarding-source.mjs"

const dom = new JSDOM("<!doctype html><html><body></body></html>", { url: "https://fixture.invalid/" })
for (const name of ["window", "document", "navigator", "HTMLElement", "Node"]) {
  Object.defineProperty(globalThis, name, { configurable: true, value: dom.window[name] })
}
globalThis.IS_REACT_ACT_ENVIRONMENT = true
const React = await import("react")
const { createRoot } = await import("react-dom/client")
const { renderToString } = await import("react-dom/server")
const loader = registerSource()
const { useSessionRemoteState } = await import("../src/components/session/use-session-remote-state.ts")
loader.deregister()

async function mount(t, { sessionKey = "A", seed = 0 } = {}) {
  const container = document.createElement("div")
  document.body.append(container)
  const root = createRoot(container)
  let latest
  let initialized = 0
  let renders = 0
  let mounted = true
  let props = { sessionKey, seed }
  function Harness({ sessionKey, seed }) {
    const [value, update] = useSessionRemoteState(sessionKey, () => { initialized++; return { sessionId: sessionKey, sequence: seed } })
    renders++
    latest = { value, update }
    return React.createElement("output", null, `${value.sessionId}:${value.sequence}`)
  }
  const render = async changes => {
    props = { ...props, ...changes }
    await React.act(() => root.render(React.createElement(React.StrictMode, null, React.createElement(Harness, props))))
  }
  const unmount = async () => {
    if (!mounted) return
    mounted = false
    await React.act(() => root.unmount())
    container.remove()
  }
  t.after(unmount)
  await render({})
  return { render, unmount, container, latest: () => latest, initialized: () => initialized, renders: () => renders }
}

test("StrictMode retries initialization, not business updaters, and setters stay stable", async t => {
  const app = await mount(t)
  assert.ok(app.initialized() >= 2)
  const setter = app.latest().update
  let calls = 0
  await React.act(() => setter(current => { calls++; return { ...current, sequence: current.sequence + 1 } }))
  assert.equal(calls, 1)
  assert.equal(app.container.textContent, "A:1")
  assert.equal(app.latest().update, setter)
  const initialized = app.initialized()
  await app.render({ seed: 999 })
  assert.equal(app.initialized(), initialized)
  assert.equal(app.latest().update, setter)
  assert.equal(app.container.textContent, "A:1")
})

test("continuous mixed writes commit in order and remain exact under transition rerenders", async t => {
  const app = await mount(t)
  const update = app.latest().update
  let calls = 0
  await React.act(() => {
    update({ sessionId: "A", sequence: 10 })
    React.startTransition(() => {
      for (let index = 0; index < 100; index++) update(current => { calls++; return { ...current, sequence: current.sequence + 1 } })
    })
    update(current => { calls++; return { ...current, sequence: current.sequence + 1 } })
  })
  assert.equal(calls, 101)
  assert.equal(app.container.textContent, "A:111")
})

test("failed calculation is not published and does not poison the next update", async t => {
  const app = await mount(t)
  const initial = app.latest().value
  await React.act(() => assert.throws(() => app.latest().update(() => { throw new Error("fixture") }), /fixture/))
  assert.equal(app.latest().value, initial)
  await React.act(() => app.latest().update(current => ({ ...current, sequence: 2 })))
  assert.equal(app.container.textContent, "A:2")
})

test("session switches allocate a new owner and isolate delayed old setters", async t => {
  const app = await mount(t, { seed: 10 })
  const oldSetter = app.latest().update
  await app.render({ sessionKey: "B", seed: 1 })
  const nextSetter = app.latest().update
  assert.notEqual(nextSetter, oldSetter)
  assert.equal(app.container.textContent, "B:1")
  const renders = app.renders()
  await React.act(() => oldSetter(current => ({ ...current, sequence: 999 })))
  assert.equal(app.renders(), renders)
  assert.equal(app.container.textContent, "B:1")
  await React.act(() => nextSetter(current => ({ ...current, sequence: 2 })))
  assert.equal(app.container.textContent, "B:2")
  await app.render({ sessionKey: "A", seed: 3 })
  assert.notEqual(app.latest().update, oldSetter)
  await React.act(() => { oldSetter({ sessionId: "A", sequence: 1000 }); nextSetter({ sessionId: "B", sequence: 1000 }) })
  assert.equal(app.container.textContent, "A:3")
})

test("StrictMode subscription cleanup does not close a store; actual unmount detaches it", async t => {
  const app = await mount(t)
  const setter = app.latest().update
  await React.act(() => setter(current => ({ ...current, sequence: 5 })))
  assert.equal(app.container.textContent, "A:5")
  await app.unmount()
  const renders = app.renders()
  await React.act(() => setter(current => ({ ...current, sequence: 9 })))
  assert.equal(app.renders(), renders)
  assert.equal(app.container.textContent, "")
  const another = await mount(t, { seed: 1 })
  await React.act(() => setter({ sessionId: "A", sequence: 999 }))
  assert.equal(another.container.textContent, "A:1")
})

test("server rendering uses a stable initialized snapshot without subscribing or I/O", () => {
  function ServerFixture() {
    const [value] = useSessionRemoteState("ssr", () => ({ sequence: 11 }))
    return React.createElement("output", null, value.sequence)
  }
  assert.equal(renderToString(React.createElement(ServerFixture)), "<output>11</output>")
})

test("the actual Windows SessionDetail uses only the keyed remote-state owner", () => {
  const source = readFileSync(new URL("../src/components/session-detail.tsx", import.meta.url), "utf8").replaceAll("\r\n", "\n")
  assert.match(source, /import \{ useSessionRemoteState \} from "@\/components\/session\/use-session-remote-state"/)
  assert.match(source, /\[state, setState\] = useSessionRemoteState<SessionRemoteState \| null>\(sessionId, \(\) =>/)
  assert.doesNotMatch(source, /React\.useState<SessionRemoteState/)
  assert.doesNotMatch(source, /import[^\n]*opencode-live-preview/)
})
