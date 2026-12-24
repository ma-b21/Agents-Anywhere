import assert from "node:assert/strict"
import test from "node:test"

import { isVisibleTimelineItem } from "../src/components/session/session-utils.ts"

function timelineItem(overrides = {}) {
  return {
    id: "item-1",
    sessionId: "session-1",
    type: "message",
    status: "done",
    role: "user",
    content: { text: "hello" },
    source: { runtime: "claude" },
    orderSeq: 1,
    revision: 1,
    contentHash: "hash",
    updatedSeq: 1,
    createdAt: "2026-08-28T00:00:00Z",
    updatedAt: "2026-08-28T00:00:00Z",
    completedAt: null,
    ...overrides,
  }
}

test("hides Claude's synthetic interrupted-request user message", () => {
  for (const text of [
    "[Request interrupted by user]",
    "[Request interrupted by user for tool use]",
  ]) {
    assert.equal(isVisibleTimelineItem(timelineItem({ content: { text } })), false)
  }
})

test("hides Claude's synthetic no-response assistant message", () => {
  assert.equal(
    isVisibleTimelineItem(
      timelineItem({ role: "assistant", content: { text: "No response requested." } }),
    ),
    false,
  )
})

test("does not hide the same text outside Claude user messages", () => {
  const content = { text: "[Request interrupted by user]" }

  assert.equal(isVisibleTimelineItem(timelineItem({ source: { runtime: "codex" }, content })), true)
  assert.equal(isVisibleTimelineItem(timelineItem({ role: "assistant", content })), true)
  assert.equal(isVisibleTimelineItem(timelineItem({ type: "system", role: "system", content })), true)
  assert.equal(
    isVisibleTimelineItem(
      timelineItem({
        source: { runtime: "codex" },
        role: "assistant",
        content: { text: "No response requested." },
      }),
    ),
    true,
  )
})

test("keeps ordinary Claude user messages visible", () => {
  assert.equal(isVisibleTimelineItem(timelineItem()), true)
})

const hiddenFlags = {
  version: 1, sourceGeneration: "c6fbc64b-6391-49f5-aebe-d2e1bec4295a", hidden: true, partial: false,
}

function openCodeRoot(flags = hiddenFlags) {
  return timelineItem({
    type: "system", role: "system", source: { runtime: "opencode", itemType: "message" },
    content: { kind: "runtime", text: "", opencodeProjection: flags },
  })
}

test("hides OpenCode assistant roots and removed part/message placeholders", () => {
  for (const itemType of ["message", "removed", "removedMessage"]) {
    const item = openCodeRoot()
    item.source.itemType = itemType
    assert.equal(isVisibleTimelineItem(item), false, itemType)
  }
})

test("malformed, incomplete or unrecognized OpenCode flags cannot hide a row", () => {
  const { sourceGeneration } = hiddenFlags
  for (const flags of [
    null, [], "hidden", {}, { ...hiddenFlags, version: "1" }, { ...hiddenFlags, version: 2 },
    { ...hiddenFlags, hidden: "true" }, { ...hiddenFlags, hidden: false },
    { ...hiddenFlags, partial: undefined }, { ...hiddenFlags, partial: true }, { ...hiddenFlags, partial: 0 },
    ...[null, "", sourceGeneration.toUpperCase(), sourceGeneration + "\n",
      sourceGeneration.replace("-49f5", "-39f5"), sourceGeneration.replace("-aebe", "-febe"),
    ].map(sourceGeneration => ({ ...hiddenFlags, sourceGeneration })),
  ]) {
    assert.equal(isVisibleTimelineItem(openCodeRoot(flags)), true, JSON.stringify(flags))
  }
})

test("preserves real status, failure, message, and other runtimes even with similar content", () => {
  const root = openCodeRoot()
  const user = { ...root, type: "message", role: "user" }
  for (const row of [
    ...["codex", "claude", "dsh"].map(runtime => ({ ...root, source: { runtime } })),
    { ...root, content: { kind: "runtime", text: "" } },
    { ...root, status: "failed" },
    { ...root, content: { ...root.content, kind: "error" } },
    { ...root, content: { ...root.content, text: "OpenCode execution succeeded" } },
    user, { ...user, content: { text: JSON.stringify(root.content) } },
  ]) assert.equal(isVisibleTimelineItem(row), true)
})
