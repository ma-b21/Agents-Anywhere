import assert from "node:assert/strict"
import { readFileSync } from "node:fs"
import test from "node:test"
import * as React from "react"
import { renderToStaticMarkup } from "react-dom/server"
import { createRoot } from "react-dom/client"
import { JSDOM } from "jsdom"
import ts from "typescript"
import { registerSource } from "./helpers/onboarding-source.mjs"

const loader = registerSource()
const { Marker, MarkerContent } = await import("../src/components/ui/marker.tsx")
const { sessionRuntimeId, sessionRuntimeType } = await import("../src/features/dashboard/runtime-instances.ts")
const { canonicalTimelineItem } = await import("../src/components/session/opencode-canonical-timeline.ts")
const { firstTextOf, messageText, textOf } = await import("../src/components/session/session-utils.ts")
const { stripInjectedAttachmentMentions } = await import("../src/features/dashboard/attachments.ts")
loader.deregister()

const url = path => new URL(`../src/components/${path}`, import.meta.url)
const astOf = path => ts.createSourceFile(path, readFileSync(url(path), "utf8"), ts.ScriptTarget.Latest, true, ts.ScriptKind.TSX)
function evaluate(declarations, bindings, result) {
  const code = declarations.map(node => node.getText().replace(/^export\s+/, "")).join("\n")
  const js = ts.transpileModule(code, { compilerOptions: { target: ts.ScriptTarget.ES2022, module: ts.ModuleKind.ESNext, jsx: ts.JsxEmit.React } }).outputText
  return new Function(...Object.keys(bindings), `${js}; return ${result};`)(...Object.values(bindings))
}

// Execute the actual canonical TimelineEntry dispatcher/sanitizer. Stub only
// downstream heavy cards/menu primitives, whose real copy paths have separate
// canonical-timeline tests. This lets the real new wrapper/context run in React.
const entryAst = astOf("session/session-timeline-entry.tsx")
const names = ["TimelineEntry", "isFileChangeArtifact", "isNestedAgentCall", "timelineItemCopyText"]
const declarations = entryAst.statements.filter(node => ts.isFunctionDeclaration(node) && names.includes(node.name?.text))
assert.equal(declarations.length, names.length)
const copyItems = []
function CanonicalMenu({ item, children }) {
  copyItems.push(item)
  return React.createElement("div", { "data-slot": "canonical-copy-menu", "data-copy-json": JSON.stringify(item) }, children)
}
const Card = ({ item }) => React.createElement("p", { "data-slot": "canonical-card" }, item.content.text)
const { TimelineEntry } = evaluate(declarations, {
  React, canonicalTimelineItem, cn: (...values) => values.filter(Boolean).join(" "), textOf, firstTextOf, messageText, stripInjectedAttachmentMentions,
  TimelineEntryContextMenu: CanonicalMenu, MessageCard: Card, ToolCard: Card, MarkerCard: Card, SystemCard: Card, ArtifactCard: Card, UnknownTimelineItem: Card,
}, `{ ${names.join(",")} }`)
const ast = astOf("session/opencode-preview-view.tsx")
const uiDeclarations = ast.statements.filter(node => ts.isFunctionDeclaration(node) || ts.isVariableStatement(node))
const ui = evaluate(uiDeclarations, {
  React, TimelineEntry, sessionRuntimeId, sessionRuntimeType, Marker, MarkerContent,
  useTranslations: () => key => key === "opencodeTemporaryPreview" ? "Temporary preview · unconfirmed" : key,
}, "({ OpenCodePreviewProvider, OpenCodeTimelineEntry, OpenCodeTemporaryPreview, selectOpenCodePreview })")

const SCOPE = { sessionId: `opencode-${"a".repeat(64)}`, runtimeId: "fixture", sourceGeneration: "c6fbc64b-6391-49f5-aebe-d2e1bec4295a" }
const PART = `opencode-item-${"b".repeat(64)}`
const BODY = '<img src=x onerror="bad()"> **not bold** [not a link](https://invalid.example)\nsecond line'
const session = { id: SCOPE.sessionId, runtime: "opencode", runtimeId: SCOPE.runtimeId }
function item(kind = "text") {
  return {
    id: PART, sessionId: SCOPE.sessionId, type: kind === "text" ? "message" : "system", role: "assistant", status: "running",
    content: { kind: kind === "text" ? "markdown" : "reasoning", text: "confirmed canonical",
      opencodeProjection: { version: 1, hidden: false, partial: false, sourceGeneration: SCOPE.sourceGeneration } },
    source: { runtime: "opencode", runtimeId: SCOPE.runtimeId, itemType: kind }, updatedSeq: 12, revision: 1, contentHash: "wire-hash",
  }
}
const view = (text = BODY) => Object.freeze({ scope: Object.freeze({ ...SCOPE }), overlays: Object.freeze([
  Object.freeze({ partId: PART, previewId: "A", keyVersion: 2, expiresAt: 12345, text }),
]) })
const props = (value = item()) => ({ token: "fixture", session, item: value, resolvingNoticeId: null, resolvingActionId: null, onRespondInteraction() {} })
const tree = (value, overrides = {}) => React.createElement(ui.OpenCodePreviewProvider, { value },
  React.createElement(ui.OpenCodeTimelineEntry, { ...props(), ...overrides }))
const domOf = element => new JSDOM(renderToStaticMarkup(element)).window.document

for (const kind of ["text", "reasoning"]) {
  test(`actual ${kind} preview is a labeled plain-text sibling of the real canonical dispatcher`, () => {
    const value = item(kind)
    const document = domOf(tree(view(), { item: value }))
    const menu = document.querySelector('[data-slot="canonical-copy-menu"]')
    const preview = document.querySelector('[data-slot="opencode-temporary-preview"]')
    assert.ok(preview)
    assert.equal(menu.parentNode, preview.parentNode)
    assert.equal(menu.contains(preview), false)
    assert.equal(preview.querySelector("pre").textContent, BODY)
    assert.match(preview.getAttribute("aria-label"), /unconfirmed/)
    assert.ok(preview.querySelector('[data-slot="marker"]'))
    assert.equal(preview.querySelectorAll("img,a,strong,script,button").length, 0)
    assert.equal(menu.querySelector('[data-slot="canonical-card"]').textContent, "confirmed canonical")
    assert.equal(menu.getAttribute("data-copy-json").includes(BODY), false)
    assert.equal(copyItems.at(-1).contentHash, "wire-hash")
    assert.equal(copyItems.at(-1), value)
    assert.ok(preview.querySelector("pre").className.includes("max-h-64"))
  })
}

test("raw callers still use actual canonical sanitation without adding preview text to item-copy props", () => {
  const raw = item()
  raw.content.opencodeProjection.livePreview = { text: "raw-private-marker" }
  const document = domOf(tree(view(), { item: raw }))
  assert.ok(document.querySelector('[data-slot="opencode-temporary-preview"]'))
  const canonical = copyItems.at(-1)
  assert.notEqual(canonical, raw)
  assert.equal(JSON.stringify(canonical).includes("livePreview"), false)
  assert.equal(JSON.stringify(canonical).includes("raw-private-marker"), false)
  assert.equal(raw.content.opencodeProjection.livePreview.text, "raw-private-marker")
})

const invalid = [
  ["readOnly", value => { value.readOnly = true }],
  ["different session", value => { value.session = { ...session, id: "other" } }],
  ["different runtime", value => { value.session = { ...session, runtime: "codex" } }],
  ["different runtime ID", value => { value.session = { ...session, runtimeId: "other" } }],
  ["different item session", value => { value.item.sessionId = "other" }],
  ["different item runtime", value => { value.item.source.runtime = "codex" }],
  ["different item runtime ID", value => { value.item.source.runtimeId = "other" }],
  ["different generation", value => { value.item.content.opencodeProjection.sourceGeneration = "other" }],
  ["different part", value => { value.item.id = "other" }],
  ["hidden", value => { value.item.content.opencodeProjection.hidden = true }],
  ["partial", value => { value.item.content.opencodeProjection.partial = true }],
  ["wrong flags version", value => { value.item.content.opencodeProjection.version = 2 }],
  ["missing flags", value => { delete value.item.content.opencodeProjection }],
  ["malformed flags", value => { value.item.content.opencodeProjection = [] }],
  ["wrong role", value => { value.item.role = "user" }],
  ["wrong type", value => { value.item.type = "tool" }],
  ["wrong item type", value => { value.item.source.itemType = "tool" }],
  ["wrong content kind", value => { value.item.content.kind = "unknown" }],
]
for (const [name, change] of invalid) {
  test(`actual UI rejects ${name} while leaving canonical rendering intact`, () => {
    const value = props()
    change(value)
    assert.equal(ui.selectOpenCodePreview(view(), value.session, value.item, value.readOnly ?? false), null)
    const document = domOf(tree(view(), value))
    assert.equal(document.querySelector('[data-slot="opencode-temporary-preview"]'), null)
    assert.ok(document.querySelector('[data-slot="canonical-copy-menu"]'))
  })
}

test("readOnly and shared callers cannot reveal context text; no provider means no preview", () => {
  assert.equal(domOf(tree(view(), { readOnly: true })).body.textContent.includes(BODY), false)
  const document = domOf(React.createElement(ui.OpenCodeTimelineEntry, props()))
  assert.equal(document.querySelector('[data-slot="opencode-temporary-preview"]'), null)
  assert.equal(document.body.textContent, "confirmed canonical")
})

test("selector rejects malformed canonical source/content without touching a gate or clock", () => {
  for (const value of [null, undefined, [], "opaque", 1]) {
    assert.equal(ui.selectOpenCodePreview(view(), session, { ...item(), source: value }, false), null)
    assert.equal(ui.selectOpenCodePreview(view(), session, { ...item(), content: value }, false), null)
  }
  const values = view()
  const selected = ui.selectOpenCodePreview(values, session, item(), false)
  for (let index = 0; index < 1000; index++) assert.equal(ui.selectOpenCodePreview(values, session, item(), false), selected)
})

async function withRoot(run) {
  const dom = new JSDOM("<div id='root'></div>")
  const saved = { window: globalThis.window, document: globalThis.document, act: globalThis.IS_REACT_ACT_ENVIRONMENT }
  globalThis.window = dom.window
  globalThis.document = dom.window.document
  globalThis.IS_REACT_ACT_ENVIRONMENT = true
  const root = createRoot(document.getElementById("root"))
  try {
    await run(root)
  } finally {
    await React.act(() => root.unmount())
    dom.window.close()
    globalThis.window = saved.window
    globalThis.document = saved.document
    globalThis.IS_REACT_ACT_ENVIRONMENT = saved.act
  }
}

test("real React context updates show a later cached view then remove only the temporary region", () => withRoot(async root => {
  await React.act(() => root.render(tree(view("first"))))
  const card = document.querySelector('[data-slot="canonical-copy-menu"]')
  await React.act(() => root.render(tree(view("second"))))
  assert.equal(document.querySelector("pre").textContent, "second")
  assert.equal(document.querySelector('[data-slot="canonical-copy-menu"]'), card)
  await React.act(() => root.render(tree(null)))
  assert.equal(document.querySelector('[data-slot="opencode-temporary-preview"]'), null)
  assert.equal(document.querySelector('[data-slot="canonical-copy-menu"]'), card)
  assert.equal(card.textContent, "confirmed canonical")
}))

test("draft changes reuse rendered history while previews, permissions and session changes invalidate it", async () => {
  const detail = astOf("session-detail.tsx").statements.find(node => node.name?.text === "SessionDetail")
  const declarations = detail.body.statements.filter(node => ts.isVariableStatement(node)
    && ["handleRespondInteraction", "timelineEntries"].includes(node.declarationList.declarations[0].name.getText()))
  assert.equal(declarations.length, 2)
  const seen = []
  const inputs = {
    React, session, state: { openCodePreview: null, timelineResetVersion: 0 }, token: "initial",
    openCode: true, resolvingNoticeId: null, resolvingActionId: null, noticeActionOwner: null, approvalBlocked: false,
    tSession: key => key, removeNoticeFromState() {}, retryOpenCodeCapabilities() {},
    codexQuestions: new Map(), codexDrafts: {},
    timelineGroups: [{ kind: "single", item: item() }],
    timelineGroupKey: group => group.item.id, timelineGroupItems: group => [group.item],
    timelineGroupOpenByKey: {}, timelineItemOpenById: {}, handleTimelineGroupOpenChange() {}, handleTimelineItemOpenChange() {},
    turnActionsByGroupKey: new Map(), completedTurnReviewsByEndItemId: new Map(), interactionByTarget: new Map(),
    onOpenReview: undefined,
    OpenCodePreviewProvider: ui.OpenCodePreviewProvider,
    TimelineGroupEntry(props) {
      seen.push(props)
      return React.createElement(ui.OpenCodeTimelineEntry, { ...props, item: props.group.item })
    },
  }
  function History(props) {
    return evaluate(declarations, { ...inputs, ...props }, "timelineEntries")
  }
  await withRoot(async root => {
    const render = async (patch = {}) => {
      Object.assign(inputs, patch)
      await React.act(() => root.render(React.createElement(History, { ...inputs })))
    }
    await render()
    await render({ composerDraft: "new text" })
    assert.equal(seen.length, 1)
    await render({ state: { ...inputs.state, openCodePreview: view("next preview") } })
    assert.equal(document.querySelector("pre").textContent, "next preview")
    const respond = seen.at(-1).onRespondInteraction
    await render({ approvalBlocked: true, noticeActionOwner: "" })
    assert.equal(seen.at(-1).resolvingNoticeId, "")
    assert.notEqual(seen.at(-1).onRespondInteraction, respond)
    await render({ token: "renewed" })
    assert.equal(seen.at(-1).token, "renewed")
    await render({ session: { ...session, id: "other" } })
    assert.equal(document.querySelector("pre"), null)
    await render({ session: null })
    assert.equal(document.getElementById("root").childElementCount, 0)
  })
})

test("real SessionDetail scopes the provider and all single/tool/reasoning/agent group entries use the wrapper", () => {
  const detailAst = astOf("session-detail.tsx")
  const imports = detailAst.statements.filter(ts.isImportDeclaration)
  const wrapperImport = imports.find(node => node.moduleSpecifier.text === "@/components/session/opencode-preview-view")
  assert.ok(wrapperImport)
  assert.match(wrapperImport.getText(), /OpenCodeTimelineEntry as TimelineEntry/)
  assert.equal(imports.some(node => node.moduleSpecifier.text === "@/components/session/session-timeline-entry"), false)
  let provider, entries = 0
  function visit(node) {
    if (ts.isJsxElement(node) && node.openingElement.tagName.getText() === "OpenCodePreviewProvider") provider = node
    if (ts.isJsxSelfClosingElement(node) && node.tagName.getText() === "TimelineEntry") entries++
    ts.forEachChild(node, visit)
  }
  visit(detailAst)
  assert.ok(provider)
  assert.match(provider.openingElement.getText(), /state\?\.openCodePreview \?\? null/)
  assert.match(provider.getText(), /timelineGroups\.map/)
  assert.equal(entries, 3)
  const text = readFileSync(url("session/opencode-preview-view.tsx"), "utf8")
  assert.doesNotMatch(text, /performance\.|Date\.|\.sweep\(|\.snapshot\(|nextExpiry\(|dangerouslySetInnerHTML|MarkdownText/)
})

test("temporary preview labels exist in both production locales", () => {
  for (const locale of ["en", "zh-CN"]) {
    const messages = JSON.parse(readFileSync(new URL(`../messages/${locale}.json`, import.meta.url), "utf8"))
    assert.ok(messages.dashboard.session.opencodeTemporaryPreview)
    assert.match(messages.dashboard.session.opencodeTemporaryPreview, locale === "en" ? /unconfirmed/ : /尚未确认/)
  }
})
