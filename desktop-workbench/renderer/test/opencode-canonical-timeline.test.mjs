import assert from "node:assert/strict"
import { readFileSync } from "node:fs"
import test from "node:test"
import ts from "typescript"
import { registerSource } from "./helpers/onboarding-source.mjs"

const loader = registerSource()
const { canonicalTimelineItem, canonicalTimelineItems } = await import("../src/components/session/opencode-canonical-timeline.ts")
const { mergeTimelineItems, mergeTimelineSnapshot, preserveOptimisticItems } = await import("../src/components/session/optimistic-timeline.ts")
const { mergeEffectiveCapabilities, stableStringify } = await import("../src/components/session/session-event-state.ts")
const { nextTimelineResetVersion, combineReviewTimeline } = await import("../src/components/session/session-review-history.ts")
const { createSessionToolSidebarStore } = await import("../src/components/session-tool-sidebar-store.ts")
const { firstTextOf, isVisibleTimelineItem, messageText, textOf, sortTimelineItems } = await import("../src/components/session/session-utils.ts")
const { stripInjectedAttachmentMentions } = await import("../src/features/dashboard/attachments.ts")
const { OpenCodeLivePreviewGate } = await import("../src/components/session/opencode-live-preview.ts")
loader.deregister()

const SCOPE = { sessionId: `opencode-${"a".repeat(64)}`, runtimeId: "fixture", sourceGeneration: "c6fbc64b-6391-49f5-aebe-d2e1bec4295a" }
const BODY = "private provisional prefix"
function item(sequence = 10, overrides = {}) {
  return {
    id: `opencode-item-${"b".repeat(64)}`, sessionId: SCOPE.sessionId,
    type: "message", status: "running", role: "assistant", orderSeq: 1,
    updatedSeq: sequence, revision: sequence, contentHash: `server-hash-${sequence}`,
    source: { runtime: "opencode", runtimeId: SCOPE.runtimeId, itemType: "text" },
    content: {
      kind: "markdown", text: "confirmed canonical", attachments: [],
      opencodeProjection: { version: 1, sourceGeneration: SCOPE.sourceGeneration, hidden: false, partial: false,
        livePreview: { version: 1, provisional: true, previewId: "A", keyVersion: 1, text: BODY } },
    },
    createdAt: "2026-11-11T00:00:00Z", updatedAt: "2026-11-11T00:00:00Z", completedAt: null,
    ...overrides,
  }
}
function deepFreeze(value) {
  if (value && typeof value === "object") { Object.freeze(value); for (const part of Object.values(value)) deepFreeze(part) }
  return value
}
function assertCanonical(value) {
  const json = JSON.stringify(value)
  assert.equal(json.includes("livePreview"), false)
  assert.equal(json.includes(BODY), false)
}

// Extract actual production declarations with the TS AST, not LF-sensitive
// source slices or hand-copied reducers. Execute only the relevant functions;
// no Next runtime, server, network, service, browser launch or model is loaded.
const detailUrl = new URL("../src/components/session-detail.tsx", import.meta.url)
const viewUrl = new URL("../src/components/session-view.tsx", import.meta.url)
const entryUrl = new URL("../src/components/session/session-timeline-entry.tsx", import.meta.url)
function sourceAst(url) { return ts.createSourceFile(url.pathname, readFileSync(url, "utf8"), ts.ScriptTarget.Latest, true, ts.ScriptKind.TSX) }
function evaluate(url, names, bindings = {}) {
  const ast = sourceAst(url)
  const declarations = new Map()
  function visit(node) {
    const name = (ts.isFunctionDeclaration(node) || ts.isVariableDeclaration(node)) ? node.name?.getText(ast) : null
    if (names.includes(name)) {
      assert.equal(declarations.has(name), false, `unique production declaration: ${name}`)
      declarations.set(name, ts.isVariableDeclaration(node) ? `const ${node.getText(ast)};` : node.getText(ast).replace(/^export\s+/, ""))
    }
    ts.forEachChild(node, visit)
  }
  visit(ast)
  for (const name of names) assert.ok(declarations.has(name), `production declaration exists: ${name}`)
  const { outputText } = ts.transpileModule([...declarations.values()].join("\n"), {
    compilerOptions: { target: ts.ScriptTarget.ES2022, module: ts.ModuleKind.ESNext, jsx: ts.JsxEmit.React },
  })
  return new Function(...Object.keys(bindings), `${outputText}; return { ${names.join(",")} };`)(...Object.values(bindings))
}
const production = evaluate(detailUrl, ["sessionStateFromSnapshot", "mergeSessionSnapshot", "mergeSessionEvent", "readPayloadValue", "isTimelineItem", "isNotice", "mergeNotices", "catalogUpdateFromEvent", "catalogsSemanticallyEqual", "sessionSemanticallyEqual", "runtimeStatesSemanticallyEqual"], {
  mergeTimelineItems, mergeTimelineSnapshot, nextTimelineResetVersion, mergeEffectiveCapabilities, stableStringify,
})
function snapshot(items) {
  return { session: { id: SCOPE.sessionId, runtime: "opencode", runtimeId: SCOPE.runtimeId, updatedSeq: 10 },
    state: null, timeline: { items, nextSeq: Math.max(0, ...items.map(value => value.updatedSeq)), hasMore: false },
    notices: [], catalogs: {}, effectiveCapabilities: null, eventCursor: "seq:10", serverTime: "fixture" }
}
function event(raw, type = "timeline.item_updated") {
  return { type, sessionId: SCOPE.sessionId, sequence: raw.updatedSeq, cursor: `seq:${raw.updatedSeq}`, payload: { item: raw } }
}

function rootUpdate(sequence, hidden) {
  return item(sequence, {
    type: "system", role: "system", status: hidden ? "done" : "failed",
    source: { runtime: "opencode", runtimeId: SCOPE.runtimeId, itemType: "message" },
    content: {
      kind: hidden ? "runtime" : "error", text: hidden ? "" : "OpenCode step failed",
      opencodeProjection: { version: 1, sourceGeneration: SCOPE.sourceGeneration, hidden, partial: false },
    },
  })
}

test("hidden OpenCode roots join adjacent tool runs without losing same-ID updates or interaction boundaries", () => {
  const { groupTimelineItems } = evaluate(detailUrl, [
    "groupTimelineItems", "nestedAgentParentId", "isReconnectErrorItem", "reconnectMessage", "recordOf", "isToolRunBarItem",
  ], { textOf })
  const groups = (state, targets = []) => groupTimelineItems(state.items.filter(isVisibleTimelineItem), new Set(targets))
  const step = (seq, kind) => item(seq, {
    id: kind + seq, orderSeq: seq, status: "done", type: kind === "reasoning" ? "system" : "tool",
    role: kind === "reasoning" ? "assistant" : "tool", content: { kind },
  })
  const root = (seq, hidden) => ({ ...rootUpdate(seq, hidden), orderSeq: 3 })
  const initial = production.sessionStateFromSnapshot(snapshot([
    step(1, "reasoning"), step(2, "tool"), root(3, false), step(4, "reasoning"), step(5, "tool"),
  ]))
  assert.deepEqual(groups(initial).map(g => g.kind), ["tool-run", "single", "tool-run"])
  const recovered = production.mergeSessionEvent(initial, event(root(6, true)))
  assert.equal(recovered.items.length, 5)
  assert.equal(recovered.items[2].updatedSeq, 6)
  const joined = groups(recovered)
  assert.deepEqual(joined.map(g => g.kind), ["tool-run"])
  assert.deepEqual(joined[0].items.map(i => i.id), ["reasoning1", "tool2", "reasoning4", "tool5"])
  assert.deepEqual(groups(recovered, ["tool2"]).map(g => g.kind), ["single", "single", "tool-run"])
  const replayed = production.mergeSessionEvent(recovered, event(root(3, false)))
  assert.deepEqual(groups(replayed), joined)
  const failed = production.mergeSessionEvent(replayed, event(root(7, false)))
  assert.deepEqual(groups(failed).map(g => g.kind), ["tool-run", "single", "tool-run"])
  assert.equal(groups(failed)[1].item.status, "failed")
})

test("canonical sanitizer copies only marker paths, preserves canonical and all server identity facts", () => {
  const raw = deepFreeze(item())
  const before = JSON.stringify(raw)
  const clean = canonicalTimelineItem(raw)
  assertCanonical(clean)
  assert.notEqual(clean, raw)
  assert.notEqual(clean.content, raw.content)
  assert.notEqual(clean.content.opencodeProjection, raw.content.opencodeProjection)
  assert.equal(clean.source, raw.source)
  assert.equal(clean.content.attachments, raw.content.attachments)
  assert.equal(clean.content.text, raw.content.text)
  assert.deepEqual(clean.content.opencodeProjection, { version: 1, sourceGeneration: SCOPE.sourceGeneration, hidden: false, partial: false })
  for (const key of ["id", "sessionId", "contentHash", "revision", "updatedSeq", "orderSeq", "status", "createdAt", "updatedAt", "completedAt"]) assert.equal(clean[key], raw[key])
  assert.equal(JSON.stringify(raw), before)
  assert.equal(canonicalTimelineItem(clean), clean)
  const list = [clean]
  assert.equal(canonicalTimelineItems(list), list)
})

for (const value of [null, undefined, false, true, 0, "opaque private provisional prefix", [BODY], [{ livePreview: { text: BODY } }]]) {
  test(`malformed reserved namespace is dropped (${JSON.stringify(value)})`, () => {
    const raw = item()
    raw.content.opencodeProjection = value
    const clean = canonicalTimelineItem(raw)
    assert.equal(Object.hasOwn(clean.content, "opencodeProjection"), false)
    assert.equal(Object.hasOwn(raw.content, "opencodeProjection"), true)
    assert.equal(raw.content.opencodeProjection, value)
    assertCanonical(clean)
  })
}
for (const marker of [null, undefined, false, {}, { text: BODY }, { ...item().content.opencodeProjection.livePreview, text: "x".repeat(128 * 1024) }]) {
  test(`validity is irrelevant to canonical removal (${typeof marker})`, () => {
    const raw = item()
    raw.content.opencodeProjection.livePreview = marker
    const clean = canonicalTimelineItem(raw)
    assertCanonical(clean)
    assert.equal(Object.hasOwn(clean.content.opencodeProjection, "livePreview"), false)
    assert.equal(raw.content.opencodeProjection.livePreview, marker)
  })
}
for (const runtime of ["codex", "claude", "dsh", "opencode"]) {
  test(`items without reserved preview values preserve references (${runtime})`, () => {
    const ordinary = item(5, { id: `ordinary-${runtime}`, source: { runtime }, content: { text: BODY, unrelated: { livePreview: BODY } } })
    const flags = canonicalTimelineItem(item())
    const input = [ordinary, flags]
    assert.equal(canonicalTimelineItem(ordinary), ordinary)
    assert.equal(canonicalTimelineItems(input), input)
    assert.equal(mergeTimelineItems([], input)[0], ordinary)
    assert.equal(ordinary.content.text, BODY) // Not a general-purpose content censor.
  })
}

test("list sanitation copies only the list and changed item, is idempotent, and retains ordering", () => {
  const unchanged = canonicalTimelineItem(item(1, { id: "unaffected" }))
  const raw = item(2)
  const list = Object.freeze([unchanged, raw, unchanged])
  const clean = canonicalTimelineItems(list)
  assert.notEqual(clean, list)
  assert.equal(clean[0], unchanged)
  assert.equal(clean[2], unchanged)
  assertCanonical(clean)
  assert.equal(canonicalTimelineItems(clean), clean)
  assert.equal(list[1], raw)
})

test("real merge sanitizes both old current and incoming while retaining sequence/optimistic policy", () => {
  const current = item(20)
  const stale = item(19, { content: { text: "stale" } })
  const merged = mergeTimelineItems([current], [stale])
  assertCanonical(merged)
  assert.equal(merged[0].updatedSeq, 20)
  assert.equal(merged[0].content.text, "confirmed canonical")
  assert.ok(Object.hasOwn(current.content.opencodeProjection, "livePreview"))
  const newest = item(21)
  assertCanonical(mergeTimelineItems(merged, [newest]))
  const equal = item(21, { content: { text: "later equal-sequence arrival" } })
  assert.equal(mergeTimelineItems([newest], [equal])[0], equal)
  const optimistic = item(1, { id: "optimistic-message:msg", role: "user", source: { optimistic: true } })
  const preserved = preserveOptimisticItems([newest], [optimistic])
  assertCanonical(preserved)
  assert.equal(preserved.length, 2)
  assert.equal(preserved.find(value => value.id === optimistic.id).source.optimistic, true)
  assertCanonical(mergeTimelineSnapshot([current, optimistic], 20, [item(19)], 19).items)
})

test("actual initial snapshot, full snapshot merge, live event and recovery snapshot all publish canonical items", () => {
  const raw = item(10)
  const initial = production.sessionStateFromSnapshot(snapshot([raw]))
  assertCanonical(initial)
  const liveRaw = item(11)
  const live = production.mergeSessionEvent(initial, event(liveRaw))
  assertCanonical(live)
  assert.equal(live.items[0].contentHash, liveRaw.contentHash)
  const recoveryRaw = item(12)
  const recovered = production.mergeSessionEvent(live, {
    type: "timeline.snapshot", sequence: 12, cursor: "seq:12", sessionId: SCOPE.sessionId, payload: { items: [recoveryRaw] },
  })
  assertCanonical(recovered)
  const refreshed = production.mergeSessionSnapshot(recovered, production.sessionStateFromSnapshot(snapshot([item(13)])))
  assertCanonical(refreshed)
  assert.equal(refreshed.items[0].updatedSeq, 13)
  assert.equal(raw.content.opencodeProjection.livePreview.text, BODY)
  assert.equal(liveRaw.content.opencodeProjection.livePreview.text, BODY)
})

test("pure merge does not destroy original evidence: gate must remember cold version from raw input", () => {
  const raw = item(10)
  const canonical = production.sessionStateFromSnapshot(snapshot([raw]))
  assertCanonical(canonical)
  const ws = {}
  const gate = new OpenCodeLivePreviewGate(SCOPE, ws)
  gate.subscribe(ws, 10, 0)
  gate.observeSnapshot(ws, raw, 0, 0)
  const replay = item(11)
  gate.observeLive(ws, event(replay), canonical.items[0].updatedSeq, 1, 1)
  assert.deepEqual(gate.snapshot(ws, 1), []) // Same key version cannot resurrect.
  const nextVersion = item(12)
  nextVersion.content.opencodeProjection.livePreview.keyVersion = 2
  gate.observeLive(ws, event(nextVersion), 11, 2, 2)
  assert.equal(gate.snapshot(ws, 2)[0].text, BODY)
})

test("actual memory callback forwards canonical state through the actual review store adapter", () => {
  const state = production.sessionStateFromSnapshot(snapshot([item()]))
  const store = createSessionToolSidebarStore()
  const adapterUrl = new URL("../src/components/session-tool-sidebar-state.tsx", import.meta.url)
  const { updateSessionReviewTimeline } = evaluate(adapterUrl, ["updateSessionReviewTimeline"])
  let memory
  const { handleMemorySnapshotUpdated } = evaluate(viewUrl, ["handleMemorySnapshotUpdated"], {
    React: { useCallback: callback => callback }, detailSessionId: SCOPE.sessionId, toolSidebarStore: store,
    setMemorySnapshot: value => { memory = value }, updateSessionReviewTimeline,
  })
  const ast = sourceAst(detailUrl)
  const callbacks = []
  function visit(node) {
    if (ts.isCallExpression(node) && node.expression.getText(ast) === "React.useEffect" && node.arguments[0]?.getText(ast).includes("pendingInteractionCount:")) callbacks.push(node.arguments[0])
    ts.forEachChild(node, visit)
  }
  visit(ast)
  assert.equal(callbacks.length, 1)
  const code = ts.transpileModule(`const publishMemory = ${callbacks[0].getText(ast)};`, { compilerOptions: { target: ts.ScriptTarget.ES2022, module: ts.ModuleKind.ESNext } }).outputText
  const { blockingInteractions } = evaluate(detailUrl, ["blockingInteractions", "openInteractions"])
  new Function("state", "onMemorySnapshotUpdated", "blockingInteractions", `${code}; publishMemory();`)(state, handleMemorySnapshotUpdated, blockingInteractions)
  assertCanonical(memory)
  const cached = store.getReviewTimeline(SCOPE.sessionId)
  assert.equal(cached.items, state.items)
  assertCanonical(cached)
  const history = { items: [item(1, { id: "older", orderSeq: 0 })], hasMore: false, error: null, resetVersion: 0 }
  assertCanonical(combineReviewTimeline(history, { ...cached, resetVersion: 0 }, mergeTimelineItems))
})

const jsxReact = { createElement: (type, props, ...children) => ({ type, props: { ...props, children } }) }
const uiBindings = Object.fromEntries(["MessageCard", "ToolCard", "MarkerCard", "SystemCard", "ArtifactCard", "UnknownTimelineItem", "ContextMenu", "ContextMenuTrigger", "ContextMenuContent", "ContextMenuItem", "ContextMenuSeparator", "Copy", "Braces"].map(name => [name, name]))
test("actual TimelineEntry sanitizes raw items for all rendering branches and actual context-menu JSON copy", async () => {
  const copied = []
  const { TimelineEntry, TimelineEntryContextMenu } = evaluate(entryUrl, ["TimelineEntry", "TimelineEntryContextMenu", "timelineItemCopyText", "isFileChangeArtifact", "isNestedAgentCall"], {
    ...uiBindings, React: jsxReact, textOf, messageText, firstTextOf, stripInjectedAttachmentMentions,
    canonicalTimelineItem, cn: (...values) => values.filter(Boolean).join(" "),
    useTranslations: () => key => key, copyText: async value => copied.push(value), toast: { error: assert.fail },
  })
  for (const type of ["message", "system", "marker", "artifact", "unknown", "tool"]) {
    const raw = deepFreeze(item(10, { type }))
    const tree = TimelineEntry({ token: "", session: {}, item: raw, resolvingNoticeId: null, resolvingActionId: null })
    assert.equal(tree.type, TimelineEntryContextMenu)
    assertCanonical(tree.props.item)
    function inspect(node) {
      if (!node || typeof node !== "object") return
      if (node.props?.item) assertCanonical(node.props.item)
      for (const child of node.props?.children ?? []) inspect(child)
    }
    inspect(tree)
    const menu = TimelineEntryContextMenu(tree.props)
    const entries = menu.props.children[1].props.children
    await entries.find(entry => entry?.props?.children?.includes("copyItemJson")).props.onSelect()
    assertCanonical(JSON.parse(copied.at(-1)))
    assert.equal(raw.content.opencodeProjection.livePreview.text, BODY)
  }
})

test("actual download function sanitizes both memory and raw remote serialization without mutating inputs", async () => {
  const blobs = []
  const anchors = []
  const activeUrls = new Set()
  const { downloadTimelineJson } = evaluate(viewUrl, ["downloadTimelineJson"], {
    canonicalTimelineItems, Blob,
    URL: { createObjectURL: blob => { blobs.push(blob); activeUrls.add("fixture"); return "fixture" }, revokeObjectURL: url => activeUrls.delete(url) },
    document: { createElement: () => ({ click() { anchors.push(this) } }), body: { appendChild() {}, removeChild() {} } },
  })
  for (const source of ["memory", "remote"]) {
    const raw = deepFreeze(item())
    const payload = deepFreeze({ source, session: null, items: [raw], notices: [], nextSeq: 10, hasMore: false, serverTime: "fixture", exportedAt: "fixture" })
    downloadTimelineJson(payload, `${source}.json`)
    const text = await blobs.at(-1).text()
    const exported = JSON.parse(text)
    assertCanonical(exported)
    assert.equal(exported.items[0].content.text, raw.content.text)
    assert.equal(exported.items[0].contentHash, raw.contentHash)
    assert.equal(payload.items[0], raw)
    assert.equal(raw.content.opencodeProjection.livePreview.text, BODY)
    assert.equal(anchors.at(-1).download, `${source}.json`)
    assert.equal(activeUrls.size, 0)
  }
})

test("actual full remote export sanitizes each page before accumulating canonical items", async () => {
  const pages = [item(10), item(11, { id: "second", orderSeq: 2 })]
  const downloads = []
  const busy = []
  const { handleExportRemoteTimeline } = evaluate(viewUrl, ["handleExportRemoteTimeline"], {
    React: { useCallback: callback => callback }, token: "fixture", session: { id: SCOPE.sessionId }, exporting: false,
    setExporting: value => busy.push(value), t: key => key, canonicalTimelineItems, sortTimelineItems,
    toast: { success() {}, error: assert.fail }, downloadTimelineJson: payload => downloads.push(payload),
    dashboardApi: {
      getSessionSnapshot: async () => snapshot([pages[0]]),
      getSessionTimeline: async (_token, _session, afterSeq) => ({ items: [pages[afterSeq === 0 ? 0 : 1]], hasMore: afterSeq === 0, nextSeq: afterSeq === 0 ? 10 : 11, serverTime: "fixture" }),
    },
  })
  await handleExportRemoteTimeline()
  assert.deepEqual(busy, [true, false])
  assert.equal(downloads.length, 1)
  assert.equal(downloads[0].items.length, 2)
  assertCanonical(downloads[0])
  for (const raw of pages) assert.equal(raw.content.opencodeProjection.livePreview.text, BODY)
})
