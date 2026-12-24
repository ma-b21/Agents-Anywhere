import assert from "node:assert/strict"
import { readFileSync } from "node:fs"
import test from "node:test"
import ts from "typescript"

const read = (root, path) => readFileSync(new URL(`${root}${path}`, import.meta.url), "utf8").replaceAll("\r\n", "\n")

// These modules intentionally share the reviewed contract. session-view.tsx
// is not listed: Web has a different host/toolbar/floating-panel layout.
for (const path of [
  "src/components/session-detail.tsx",
  "src/components/session/session-timeline-entry.tsx",
  "src/components/session/session-utils.ts",
  "src/components/session/optimistic-timeline.ts",
  "src/components/session/session-event-buffer.ts",
  "src/components/session/session-remote-store.ts",
  "src/components/session/use-session-remote-state.ts",
  "src/components/session/opencode-canonical-timeline.ts",
  "src/components/session/opencode-preview-owner.ts",
  "src/components/session/opencode-preview-view.tsx",
]) {
  test(`Web actual preview port preserves reviewed Desktop module: ${path}`, () => {
    assert.equal(read("../", path), read("../../desktop-workbench/renderer/", path))
  })
}

function withoutCapabilityEqualityImplementation(source) {
  const ast = ts.createSourceFile("session-event-state.ts", source, ts.ScriptTarget.Latest, true)
  const helper = ast.statements.find(node => ts.isFunctionDeclaration(node) && node.name?.text === "capabilitySetSemanticValue")
  assert.ok(helper)
  return source.slice(0, helper.getStart(ast)) + "/* local capability equality optimization */" + source.slice(helper.end)
}

test("receipt/cursor/recovery parity excludes only Web's existing capability equality optimization", () => {
  const path = "src/components/session/session-event-state.ts"
  assert.equal(
    withoutCapabilityEqualityImplementation(read("../", path)),
    withoutCapabilityEqualityImplementation(read("../../desktop-workbench/renderer/", path)),
  )
})
