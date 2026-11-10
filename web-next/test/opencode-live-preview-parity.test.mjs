import assert from "node:assert/strict"
import { readFileSync } from "node:fs"
import test from "node:test"

for (const path of ["src/components/session/opencode-live-preview.ts", "test/opencode-live-preview.test.mjs"]) {
  test(`Web/Desktop pure preview contract stays identical: ${path}`, () => {
    const web = readFileSync(new URL(`../${path}`, import.meta.url), "utf8").replaceAll("\r\n", "\n")
    const desktop = readFileSync(new URL(`../../desktop-workbench/renderer/${path}`, import.meta.url), "utf8").replaceAll("\r\n", "\n")
    assert.equal(web, desktop)
  })
}
