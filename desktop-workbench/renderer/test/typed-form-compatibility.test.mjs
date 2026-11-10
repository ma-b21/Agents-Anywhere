import assert from "node:assert/strict"
import { readFileSync } from "node:fs"
import test from "node:test"

import { readInputRequestForm } from "../src/components/session/input-request.ts"

const typedForm = JSON.parse(readFileSync(
  new URL("../../../contracts/protocol/1.0/fixtures/valid/typed-form/mixed.json", import.meta.url),
  "utf8",
))

test("old inputRequest v1 parser does not reinterpret typedForm as Codex questions", () => {
  const notice = {
    type: "interaction",
    interactionType: "input_request",
    title: "Upgrade this client or use the native client",
    responseRequired: true,
    actions: [{ actionId: "submit", label: "Submit", input: { required: true, uiSchema: typedForm } }],
  }
  assert.equal(readInputRequestForm(notice), null)
  // Unknown-component rendering can still offer a generic action. Actual
  // empty submissions are stopped by the separately tested Server write gate.
  assert.equal(notice.actions.length, 1)
})
