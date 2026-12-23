import assert from "node:assert/strict"
import { readFileSync } from "node:fs"
import test from "node:test"
import { createOutcome, matchesCatalog, modelName, openCodeCommand } from "../src/components/session/opencode-selections.ts"
import { evaluateFields, readTypedForm } from "../src/components/session/opencode-typed-form.ts"

const load = path => JSON.parse(readFileSync(new URL("../../../contracts/" + path, import.meta.url), "utf8"))
const cases = load("opencode/aa-client-cases.json")

test("OpenCode shared client cases preserve project, variant, path and create semantics", () => {
  const { scope, catalog } = cases
  assert.ok(matchesCatalog(scope, catalog))
  assert.equal(matchesCatalog({ ...scope, cwd: scope.cwd + "/other" }, catalog), false)
  assert.equal(matchesCatalog({ ...scope, runtimeId: "rti_other" }, catalog), false)
  for (const { selectionId, displayName } of catalog.models) assert.equal(modelName(selectionId), displayName)
  for (const { text, command } of cases.input) assert.equal(openCodeCommand(text), command, text)
  for (const { reply, outcome } of cases.delivery) assert.equal(createOutcome(reply), outcome)
})

test("OpenCode shared typed answers keep zero, false, empty arrays and conditional omission", () => {
  const uiSchema = load("protocol/1.0/fixtures/valid/typed-form/mixed.json")
  const fields = readTypedForm({ interactionType: "input_request", actions: [
    { actionId: "submit", input: { required: true, uiSchema } },
  ] })
  assert.ok(fields)
  for (const { drafts, payload } of cases.forms) {
    const input = new Map(Object.entries(drafts).map(([key, value]) => [key, { value }]))
    assert.deepEqual(evaluateFields(fields, input).payload, payload)
  }
})
