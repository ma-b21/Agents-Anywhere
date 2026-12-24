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
const { CodexQuestionCard, CodexReplyContext } = await import("../src/components/session/codex-question-card.tsx")
const { CodexDraftStore } = await import("../src/components/session/codex-questions.ts")
hooks.deregister()
const messages = JSON.parse(readFileSync(new URL("../messages/zh-CN.json", import.meta.url), "utf8"))

test("the live card keeps an unconfirmed steer across focus and session changes", async t => {
  const store = new CodexDraftStore()
  const requests = []
  const submit = async request => { requests.push(request); return requests.length > 1 }
  const form = { replacesText: true, questions: [{
    id: '["request_user_input_async","item",0]', prompt: "环境？", header: null,
    allowCustom: true, multiple: false, options: [{ id:"0", label:"预发", description:null }],
  }] }
  const root = createRoot(document.getElementById("root"))
  t.after(async () => { await act(async () => { root.unmount() }); dom.window.close() })
  const render = (action, draftKey = "s1") => act(async () => root.render(
    h(NextIntlClientProvider, { locale:"zh-CN", messages, timeZone:"UTC" },
      h(CodexReplyContext.Provider, { value:{ submit, action, sending:false } },
        h(CodexQuestionCard, { form, store, draftKey }, "已答原文")))))
  const button = () => document.querySelector("button:not([role=radio])")
  const input = () => document.querySelector("input[data-slot=input]")
  await render("steer")
  assert.equal(button().disabled, true)
  await act(async () => document.querySelector("[role=radio]").click())
  assert.equal(button().disabled, false)
  await act(async () => {
    input().focus()
    Object.getOwnPropertyDescriptor(window.HTMLInputElement.prototype, "value").set.call(input(), "直接输入")
    input().dispatchEvent(new Event("input", { bubbles:true }))
  })
  await act(async () => button().click())
  assert.equal(requests[0].action, "steer")
  assert.match(requests[0].content, /直接输入/)
  await render("send", "s2")
  assert.equal(input().value, "")
  await render("send")
  assert.equal(input().value, "直接输入")
  await act(async () => { input().blur(); input().focus() })
  assert.equal(button().disabled, true)
  await render("steer")
  await act(async () => button().click())
  assert.deepEqual(requests[1], requests[0])
  assert.equal(document.body.textContent, "已答原文")
})
