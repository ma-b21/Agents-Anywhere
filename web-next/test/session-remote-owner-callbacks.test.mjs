import assert from "node:assert/strict"
import { readFileSync } from "node:fs"
import test from "node:test"
import ts from "typescript"
import { JSDOM } from "jsdom"
import { registerSource } from "./helpers/onboarding-source.mjs"

const dom = new JSDOM("<!doctype html><html><body></body></html>", { url: "https://fixture.invalid/" })
for (const name of ["window", "document", "navigator", "HTMLElement", "Node"]) {
  Object.defineProperty(globalThis, name, { configurable: true, value: dom.window[name] })
}
globalThis.IS_REACT_ACT_ENVIRONMENT = true
const React = await import("react")
const { createRoot } = await import("react-dom/client")
const loader = registerSource()
const { useSessionRemoteState } = await import("../src/components/session/use-session-remote-state.ts")
loader.deregister()

// Execute the actual callback declarations, not a hand-copied implementation.
// Other component/network/UI dependencies are outside these callback tests.
const source = readFileSync(new URL("../src/components/session-detail.tsx", import.meta.url), "utf8")
const ast = ts.createSourceFile("session-detail.tsx", source, ts.ScriptTarget.Latest, true, ts.ScriptKind.TSX)
function callbackFactory(name, parameters) {
  let found
  function visit(node) {
    if (ts.isVariableDeclaration(node) && node.name.getText(ast) === name) found = node
    ts.forEachChild(node, visit)
  }
  visit(ast)
  assert.ok(found, `actual callback exists: ${name}`)
  const { outputText } = ts.transpileModule(`const ${found.getText(ast)};`, { compilerOptions: { target: ts.ScriptTarget.ES2022, module: ts.ModuleKind.ESNext } })
  return new Function(...parameters, `${outputText}; return ${name};`)
}
const removeFactory = callbackFactory("removeNoticeFromState", ["React", "setState"])
const scrollFactory = callbackFactory("scrollToBottom", ["React", "setState", "state", "pruneAfterScrollCleanupRef", "timelineRef", "INITIAL_TIMELINE_LIMIT", "distanceFromBottom", "updateScrollBottomState"])
const distanceFromBottom = () => 0
const updateScrollBottomState = () => {}

async function mount(t) {
  const container = document.createElement("div")
  document.body.append(container)
  const root = createRoot(container)
  let latest
  function Harness({ sessionKey }) {
    const [value, update] = useSessionRemoteState(sessionKey, () => ({
      session: { id: sessionKey }, notices: [{ noticeId: `${sessionKey}-approval` }],
      items: Array.from({ length: 130 }, (_, index) => ({ id: `${sessionKey}-${index}` })),
    }))
    const remove = removeFactory(React, update)
    const cleanup = React.useRef(null)
    const viewport = React.useRef(null) // Exercise the real no-viewport prune branch.
    const scroll = scrollFactory(React, update, value, cleanup, viewport, 100, distanceFromBottom, updateScrollBottomState)
    latest = { value, remove, scroll }
    return React.createElement("output", null, `${value.session.id}:${value.notices.length}:${value.items.length}`)
  }
  const render = async sessionKey => React.act(() => root.render(React.createElement(React.StrictMode, null, React.createElement(Harness, { sessionKey }))))
  t.after(async () => { await React.act(() => root.unmount()); container.remove() })
  await render("A")
  return { latest: () => latest, render, container }
}

test("actual approval-removal callback switches owner; a late A completion cannot remove B", async t => {
  const app = await mount(t)
  const removeA = app.latest().remove
  await app.render("B")
  const removeB = app.latest().remove
  assert.notEqual(removeB, removeA)
  await React.act(() => removeA("B-approval"))
  assert.equal(app.container.textContent, "B:1:130")
  await React.act(() => removeB("B-approval")) // Successful B response / notice_not_found.
  assert.equal(app.container.textContent, "B:0:130")
  await app.render("A")
  await React.act(() => removeB("A-approval"))
  assert.equal(app.container.textContent, "A:1:130")
})

test("actual scroll callback switches owner even when both sessions have the same item count", async t => {
  const app = await mount(t)
  const scrollA = app.latest().scroll
  await app.render("B")
  const scrollB = app.latest().scroll
  assert.notEqual(scrollB, scrollA)
  await React.act(() => scrollA())
  assert.equal(app.container.textContent, "B:1:130")
  await React.act(() => scrollB())
  assert.equal(app.container.textContent, "B:1:100")
  assert.equal(app.latest().value.items[0].id, "B-30")
})
