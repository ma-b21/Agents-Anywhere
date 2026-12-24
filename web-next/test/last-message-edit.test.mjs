import assert from "node:assert/strict"
import { readFileSync } from "node:fs"
import test from "node:test"
import { JSDOM } from "jsdom"
import { registerSource } from "./helpers/onboarding-source.mjs"

const dom = new JSDOM("<!doctype html><div id='root'></div>", { url: "https://fixture.invalid/", pretendToBeVisual: true })
for (const name of ["window", "document", "navigator", "HTMLElement", "HTMLInputElement", "HTMLFormElement", "HTMLButtonElement", "Element", "Node", "NodeFilter", "Event", "CustomEvent", "MutationObserver", "getComputedStyle", "requestAnimationFrame", "cancelAnimationFrame"]) {
  Object.defineProperty(globalThis, name, { configurable: true, value: dom.window[name] })
}
globalThis.ResizeObserver = class { observe() {} unobserve() {} disconnect() {} }
globalThis.IS_REACT_ACT_ENVIRONMENT = true
const { createElement: h, act } = await import("react")
const { createRoot } = await import("react-dom/client")
const { NextIntlClientProvider } = await import("next-intl")
const hooks = registerSource()
const { lastEditableMessage, LastMessageEditContext, EditMessageButton, useLastMessageEdit } =
  await import("../src/components/session/last-message-edit.tsx")
const { DashboardApi } = await import("../src/features/dashboard/api.ts")
hooks.deregister()
const messages = JSON.parse(readFileSync(new URL("../messages/zh-CN.json", import.meta.url), "utf8"))
const user = {
  id: "one", sessionId: "s", type: "message", role: "user", source: { runtime: "codex", itemType: "userMessage" },
  content: { text: "原文\n\n[Attached file: a.txt]", attachments: [{ fileId: "file_a", name: "a.txt" }] },
}

test("only the latest confirmed ordinary input is editable", () => {
  const edit = items => lastEditableMessage(items, "s", "codex")
  assert.equal(edit([user, { role: "assistant" }]).text, "原文")
  for (const last of [
    { source: { ...user.source, optimistic: true } }, { sessionId: "different" },
    { source: { ...user.source, itemType: "steeringUserMessage" } },
    { content: { text: "x", codexReplyIds: [] } }, { content: { text: "x", attachments: [{ path: "p" }] } },
  ]) assert.equal(edit([user, { ...user, ...last }]), null)
  assert.equal(lastEditableMessage([user], "s", "claude"), null)
  const oc = { ...user, source: { runtime: "opencode", itemType: "message", clientMessageId: "msg" },
    content: { text: "hello", opencodeProjection: { version: 1, partial: false, hidden: false } } }
  assert.equal(lastEditableMessage([oc], "s", "opencode").id, "one")
  assert.equal(lastEditableMessage([{ ...oc, content: { ...oc.content, steering: true } }], "s", "opencode"), null)
  assert.equal(lastEditableMessage([{ ...oc, content: { ...oc.content,
    opencodeProjection: { partial: true, hidden: false } } }], "s", "opencode"), null)
})

test("a rejected edit is never dispatched as an ordinary message", async () => {
  const calls = []
  const api = new DashboardApi({ post: async (...args) => {
    calls.push(args)
    return { ok: true, result: { ok: false, message: "changed" } }
  } })
  const stop = { action: "stop", targetItemId: "one" }
  await assert.rejects(api.editLastMessage("token", "s/1", stop), /changed/)
  assert.deepEqual(calls, [["/sessions/s%2F1/runtime/messages/edit-last", stop, { token: "token" }]])
})

function Harness(options) {
  const { action, editor } = useLastMessageEdit(options)
  return h(LastMessageEditContext.Provider, { value: action },
    h(EditMessageButton, { itemId: "older" }), h(EditMessageButton, { itemId: "one" }), editor,
    h("div", { hidden: !!editor }, h("input", { defaultValue: "原草稿" })))
}

test("stop, cancel, stale target, and explicit retry preserve the correct message and draft", async t => {
  const requests = []
  let reject = true
  const execute = async request => {
    requests.push(request)
    if (request.action === "resend" && reject) throw new Error("uncertain")
    return true
  }
  const root = createRoot(document.getElementById("root"))
  t.after(async () => { await act(async () => root.unmount()); dom.window.close() })
  const render = (status, items = [user], supported = true, sessionId = "s") => act(async () => {
    const cap = { runtimeId: "r", allowed: true, supported: true, available: true }
    const capabilities = { capabilities: [
      { ...cap, capabilityId: "session.send_message", metadata: { editLastMessage: supported }, available: status === "idle" },
      { ...cap, capabilityId: "session.interrupt" },
    ] }
    root.render(h(NextIntlClientProvider, { messages, locale: "zh-CN", timeZone: "UTC" },
      h(Harness, { sessionId, items, status, scope: { runtimeId: "r", runtimeType: "codex" },
        enabled: true, capabilities, execute })))
  })
  const click = button => act(async () => button.click())
  const first = () => document.querySelector("button")
  const send = () => [...document.querySelectorAll("button")].find(b => b.textContent === "重新发送")
  const cancel = () => [...document.querySelectorAll("button")].find(b => b.textContent === "取消")
  const editor = () => document.querySelector("textarea")
  await render("idle", [user], false)
  assert.equal(first(), null)
  await render("running")
  assert.equal(document.querySelectorAll("button").length, 1)
  const draft = document.querySelector("input")
  await click(first())
  assert.deepEqual(requests, [{ action: "stop", targetItemId: "one" }])
  assert.equal(send().disabled, true)
  assert.equal(editor().value, "原文")
  await render("idle")
  assert.equal(send().disabled, false)
  await click(first()) // remove retained file
  await click(cancel())
  assert.equal(document.querySelector("input"), draft)
  assert.equal(draft.value, "原草稿")
  assert.equal(requests.length, 1)
  await click(first())
  await render("idle", [user, { ...user, id: "new" }])
  assert.equal(send().disabled, true)
  await click(cancel())
  await render("idle")
  await click(first())
  await act(async () => {
    Object.getOwnPropertyDescriptor(window.HTMLTextAreaElement.prototype, "value").set.call(editor(), "改后")
    editor().dispatchEvent(new Event("input", { bubbles:true }))
  })
  await click(send())
  assert.equal(requests[1].content, "改后")
  assert.equal(requests[1].action, "resend")
  assert.equal(requests[1].targetItemId, "one")
  assert.deepEqual(requests[1].attachments, [{ fileId: "file_a" }])
  assert.equal(editor().value, "改后")
  reject = false
  await click(send())
  assert.deepEqual(requests[1], requests[2])
  assert.equal(editor(), null)
  assert.equal(draft.value, "原草稿")
  await click(first())
  await render("idle", [], true, "another-session")
  assert.equal(editor(), null)
  await render("idle")
  assert.equal(editor(), null)
  assert.equal(requests.length, 3)
})
